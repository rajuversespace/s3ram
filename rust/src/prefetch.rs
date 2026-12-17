//! Background GetPart workers that keep a sequential reader's next pages on their way.
//!
//! Each request carries the page's generation at the time it was issued. The page table bumps a
//! page's generation whenever its bytes may have changed since a fetch could have started (it
//! became resident, or was evicted dirty); a result whose generation no longer matches is stale
//! and is thrown away.

use crate::client::{Result, S3};
use crate::writeback::WriteBack;
use std::collections::{HashMap, HashSet};
use std::sync::mpsc::{Sender, channel};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::JoinHandle;

type Fetched = Result<Option<Vec<u8>>>;

struct State {
    pending: HashSet<usize>,
    ready: HashMap<usize, (u32, Fetched)>,
}

struct Shared {
    state: Mutex<State>,
    done: Condvar,
}

pub struct Prefetcher {
    shared: Arc<Shared>,
    tx: Option<Sender<(usize, u32)>>,
    workers: Vec<JoinHandle<()>>,
}

impl Prefetcher {
    pub fn new(
        s3: Arc<S3>,
        wb: Arc<WriteBack>,
        key: String,
        upload: String,
        workers: usize,
    ) -> Self {
        let shared = Arc::new(Shared {
            state: Mutex::new(State {
                pending: HashSet::new(),
                ready: HashMap::new(),
            }),
            done: Condvar::new(),
        });
        let (tx, rx) = channel::<(usize, u32)>();
        let rx = Arc::new(Mutex::new(rx));
        let workers = (0..workers.max(1))
            .map(|_| {
                let (s3, wb, key, upload, shared, rx) = (
                    s3.clone(),
                    wb.clone(),
                    key.clone(),
                    upload.clone(),
                    shared.clone(),
                    rx.clone(),
                );
                std::thread::spawn(move || {
                    loop {
                        let job = rx.lock().expect("rx").recv();
                        let Ok((page, generation)) = job else { return };
                        // An upload of the page in flight holds its newest bytes.
                        let fetched = match wb.get(page) {
                            Some(data) => Ok(Some(data.to_vec())),
                            None => s3.get_part(&key, &upload, page + 1, None),
                        };
                        let mut state = shared.state.lock().expect("state");
                        state.pending.remove(&page);
                        state.ready.insert(page, (generation, fetched));
                        shared.done.notify_all();
                    }
                })
            })
            .collect();
        Self {
            shared,
            tx: Some(tx),
            workers,
        }
    }

    /// Start fetching `page` (generation `generation`) unless it is already on its way or waiting.
    pub fn request(&self, page: usize, generation: u32) {
        let mut state = self.shared.state.lock().expect("state");
        if state.pending.contains(&page)
            || state
                .ready
                .get(&page)
                .is_some_and(|(g, _)| *g == generation)
        {
            return;
        }
        state.pending.insert(page);
        drop(state);
        self.tx
            .as_ref()
            .expect("open")
            .send((page, generation))
            .expect("workers alive");
    }

    /// The fetched bytes of `page` if it was requested (waits for one still in flight).
    pub fn take(&self, page: usize) -> Option<(u32, Fetched)> {
        let mut state = self.shared.state.lock().expect("state");
        while state.pending.contains(&page) {
            state = self.shared.done.wait(state).expect("state");
        }
        state.ready.remove(&page)
    }

    /// Pages fetched or on their way and not yet taken.
    pub fn queued(&self) -> usize {
        let state = self.shared.state.lock().expect("state");
        state.pending.len() + state.ready.len()
    }

    /// Wait for every fetch in flight, then forget all results.
    pub fn clear(&self) {
        let mut state = self.shared.state.lock().expect("state");
        while !state.pending.is_empty() {
            state = self.shared.done.wait(state).expect("state");
        }
        state.ready.clear();
    }
}

impl Drop for Prefetcher {
    fn drop(&mut self) {
        self.tx.take();
        for w in self.workers.drain(..) {
            let _ = w.join();
        }
    }
}
