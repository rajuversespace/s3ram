//! Background UploadPart workers for evicted dirty pages.
//!
//! A page being uploaded stays readable here until its upload finishes. At most one upload per
//! page is in flight, so an older upload can never land after a newer one.

use crate::client::{Result, S3, S3Error};
use std::collections::HashMap;
use std::sync::mpsc::{Sender, channel};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::JoinHandle;

struct State {
    inflight: HashMap<usize, Arc<[u8]>>,
    error: Option<S3Error>,
}

struct Shared {
    state: Mutex<State>,
    done: Condvar,
}

pub struct WriteBack {
    shared: Arc<Shared>,
    tx: Option<Sender<(usize, Arc<[u8]>)>>,
    workers: Vec<JoinHandle<()>>,
    max_inflight: usize,
}

impl WriteBack {
    pub fn new(
        s3: Arc<S3>,
        key: String,
        upload: String,
        workers: usize,
        max_inflight: usize,
    ) -> Self {
        let shared = Arc::new(Shared {
            state: Mutex::new(State {
                inflight: HashMap::new(),
                error: None,
            }),
            done: Condvar::new(),
        });
        let (tx, rx) = channel::<(usize, Arc<[u8]>)>();
        let rx = Arc::new(Mutex::new(rx));
        let workers = (0..workers.max(1))
            .map(|_| {
                let (s3, key, upload, shared, rx) = (
                    s3.clone(),
                    key.clone(),
                    upload.clone(),
                    shared.clone(),
                    rx.clone(),
                );
                std::thread::spawn(move || {
                    loop {
                        let job = rx.lock().expect("rx").recv();
                        let Ok((page, data)) = job else { return };
                        let result = s3.upload_part(&key, &upload, page + 1, &data);
                        let mut state = shared.state.lock().expect("state");
                        state.inflight.remove(&page);
                        if let Err(e) = result {
                            state.error.get_or_insert(e);
                        }
                        shared.done.notify_all();
                    }
                })
            })
            .collect();
        Self {
            shared,
            tx: Some(tx),
            workers,
            max_inflight: max_inflight.max(1),
        }
    }

    /// Queue `data` as page `page`; waits while that page is still uploading or the queue is full.
    pub fn submit(&self, page: usize, data: Arc<[u8]>) -> Result<()> {
        let mut state = self.shared.state.lock().expect("state");
        while state.inflight.contains_key(&page) || state.inflight.len() >= self.max_inflight {
            state = self.shared.done.wait(state).expect("state");
        }
        if let Some(e) = state.error.take() {
            return Err(e);
        }
        state.inflight.insert(page, data.clone());
        drop(state);
        self.tx
            .as_ref()
            .expect("open")
            .send((page, data))
            .expect("workers alive");
        Ok(())
    }

    /// The bytes of `page` if an upload of it is still in flight.
    pub fn get(&self, page: usize) -> Option<Arc<[u8]>> {
        self.shared
            .state
            .lock()
            .expect("state")
            .inflight
            .get(&page)
            .cloned()
    }

    /// Wait for every queued upload; report the first error.
    pub fn drain(&self) -> Result<()> {
        let mut state = self.shared.state.lock().expect("state");
        while !state.inflight.is_empty() {
            state = self.shared.done.wait(state).expect("state");
        }
        state.error.take().map_or(Ok(()), Err)
    }
}

impl Drop for WriteBack {
    fn drop(&mut self) {
        self.tx.take();
        for w in self.workers.drain(..) {
            let _ = w.join();
        }
    }
}
