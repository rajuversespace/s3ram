//! Background UploadPart workers for evicted or flushed dirty pages.
//!
//! A page being uploaded stays readable here until its upload finishes. At most one upload per
//! page is in flight, so an older upload can never land after a newer one. A page written without
//! being fetched first (only some byte ranges valid) is merged here: the worker reads the stored
//! part, lays the written ranges over it, and uploads the result. Readers of a page still being
//! merged wait for the merged bytes, so they never see the stored part without the new writes.

use crate::client::{Result, S3, S3Error};
use std::collections::HashMap;
use std::sync::mpsc::{Sender, channel};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::JoinHandle;

/// Byte ranges `[start, end)` of a page that hold written data; the rest must come from storage.
pub type Ranges = Vec<(usize, usize)>;

/// A page's bytes, shared without copying: an evicted page's buffer is moved in as is.
pub type PageBuf = Arc<Vec<u8>>;

enum Inflight {
    Ready(PageBuf),
    Merging,
}

struct State {
    inflight: HashMap<usize, Inflight>,
    error: Option<S3Error>,
}

struct Shared {
    state: Mutex<State>,
    done: Condvar,
}

struct Job {
    page: usize,
    data: PageBuf,
    /// `Some((ranges, stored))`: only `ranges` of `data` are valid; merge them over the stored
    /// part (zeros when `stored` is false) before uploading.
    merge: Option<(Ranges, bool)>,
}

pub struct WriteBack {
    shared: Arc<Shared>,
    tx: Option<Sender<Job>>,
    workers: Vec<JoinHandle<()>>,
    max_inflight: usize,
}

/// Lay `ranges` of `src` over `dst`.
pub fn overlay(dst: &mut [u8], src: &[u8], ranges: &[(usize, usize)]) {
    for &(s, e) in ranges {
        dst[s..e].copy_from_slice(&src[s..e]);
    }
}

fn upload(s3: &S3, key: &str, upload_id: &str, shared: &Shared, job: Job) -> Result<()> {
    let bytes = match job.merge {
        None => job.data,
        Some((ranges, stored)) => {
            let mut base = if stored {
                s3.get_part(key, upload_id, job.page + 1, None)?
                    .unwrap_or_default()
            } else {
                Vec::new()
            };
            base.resize(job.data.len(), 0);
            overlay(&mut base, &job.data, &ranges);
            let merged: PageBuf = Arc::new(base);
            let mut state = shared.state.lock().expect("state");
            state
                .inflight
                .insert(job.page, Inflight::Ready(merged.clone()));
            shared.done.notify_all();
            merged
        }
    };
    s3.upload_part(key, upload_id, job.page + 1, &bytes)
}

impl WriteBack {
    pub fn new(
        s3: Arc<S3>,
        key: String,
        upload_id: String,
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
        let (tx, rx) = channel::<Job>();
        let rx = Arc::new(Mutex::new(rx));
        let workers = (0..workers.max(1))
            .map(|_| {
                let (s3, key, upload_id, shared, rx) = (
                    s3.clone(),
                    key.clone(),
                    upload_id.clone(),
                    shared.clone(),
                    rx.clone(),
                );
                std::thread::spawn(move || {
                    loop {
                        let job = rx.lock().expect("rx").recv();
                        let Ok(job) = job else { return };
                        let page = job.page;
                        let result = upload(&s3, &key, &upload_id, &shared, job);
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

    /// Queue page `page` for upload; see [`Job::merge`]. Waits while that page is still
    /// uploading or the queue is full.
    pub fn submit(&self, page: usize, data: PageBuf, merge: Option<(Ranges, bool)>) -> Result<()> {
        let mut state = self.shared.state.lock().expect("state");
        while state.inflight.contains_key(&page) || state.inflight.len() >= self.max_inflight {
            state = self.shared.done.wait(state).expect("state");
        }
        if let Some(e) = state.error.take() {
            return Err(e);
        }
        let entry = if merge.is_some() {
            Inflight::Merging
        } else {
            Inflight::Ready(data.clone())
        };
        state.inflight.insert(page, entry);
        drop(state);
        self.tx
            .as_ref()
            .expect("open")
            .send(Job { page, data, merge })
            .expect("workers alive");
        Ok(())
    }

    /// The full bytes of `page` if an upload of it is in flight (waits out a merge).
    pub fn get(&self, page: usize) -> Option<PageBuf> {
        let mut state = self.shared.state.lock().expect("state");
        loop {
            match state.inflight.get(&page) {
                None => return None,
                Some(Inflight::Ready(data)) => return Some(data.clone()),
                Some(Inflight::Merging) => state = self.shared.done.wait(state).expect("state"),
            }
        }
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
