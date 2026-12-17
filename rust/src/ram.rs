//! Paged RAM over one unfinished multipart upload: page `p` is part `p + 1`.
//!
//! Resident pages live in local memory; a miss fetches the page with GetPart, an evicted dirty
//! page goes back with UploadPart.

use crate::client::{Result, S3};
use crate::writeback::WriteBack;
use std::sync::Arc;

/// Largest read served by a ranged GetPart instead of a whole-page fault.
const RANGED_MAX: usize = 64 * 1024;

struct Slot {
    data: Option<Box<[u8]>>,
    dirty: bool,
    stored: bool,
    used: u64,
    /// Small reads served by a ranged GetPart since the page was last resident.
    ranged: u8,
}

pub struct PagedRam {
    s3: Arc<S3>,
    key: String,
    upload: String,
    pub page_size: usize,
    pub size: usize,
    slots: Vec<Slot>,
    resident: usize,
    capacity: usize,
    tick: u64,
    last_fault: Option<usize>,
    /// Consecutive faults each one page past the previous: readahead starts at 2, so a random
    /// fault that happens to land next to the last one does not pull in a window.
    streak: u32,
    pub workers: usize,
    pub readahead: usize,
    wb: WriteBack,
}

/// Run `f` over `items` on up to `workers` scoped threads; first error wins.
fn par<T: Sync, R: Send>(
    workers: usize,
    items: &[T],
    f: impl Fn(&T) -> Result<R> + Sync,
) -> Result<Vec<R>> {
    if items.len() <= 1 || workers <= 1 {
        return items.iter().map(&f).collect();
    }
    let chunk = items.len().div_ceil(workers);
    std::thread::scope(|scope| {
        let handles: Vec<_> = items
            .chunks(chunk)
            .map(|c| scope.spawn(|| c.iter().map(&f).collect::<Result<Vec<R>>>()))
            .collect();
        let mut out = Vec::with_capacity(items.len());
        for h in handles {
            out.extend(h.join().expect("worker panicked")?);
        }
        Ok(out)
    })
}

impl PagedRam {
    pub fn new(
        s3: Arc<S3>,
        key: &str,
        size: usize,
        page_size: usize,
        capacity: usize,
    ) -> Result<Self> {
        let pages = size.div_ceil(page_size);
        assert!(
            pages <= 10_000,
            "{pages} pages; a multipart upload holds at most 10,000 parts"
        );
        let upload = s3.create_upload(key)?;
        let wb = WriteBack::new(s3.clone(), key.to_string(), upload.clone(), 16, 32);
        let slots = (0..pages)
            .map(|_| Slot {
                data: None,
                dirty: false,
                stored: false,
                used: 0,
                ranged: 0,
            })
            .collect();
        Ok(Self {
            s3,
            key: key.into(),
            upload,
            page_size,
            size,
            slots,
            resident: 0,
            capacity: capacity.max(1),
            tick: 0,
            last_fault: None,
            streak: 0,
            workers: 16,
            readahead: 16,
            wb,
        })
    }

    fn page_len(&self, page: usize) -> usize {
        self.page_size.min(self.size - page * self.page_size)
    }

    /// Evict the `n` least recently used pages; dirty ones go to the background uploaders.
    fn evict(&mut self, n: usize) -> Result<()> {
        let mut resident: Vec<usize> = (0..self.slots.len())
            .filter(|&p| self.slots[p].data.is_some())
            .collect();
        resident.sort_unstable_by_key(|&p| self.slots[p].used);
        resident.truncate(n);
        for p in resident {
            let slot = &mut self.slots[p];
            let data = slot.data.take().expect("resident");
            if slot.dirty {
                slot.dirty = false;
                slot.stored = true;
                self.wb.submit(p, Arc::from(data))?;
            }
            self.resident -= 1;
        }
        Ok(())
    }

    /// Bring `pages` (none resident) in, fetching the stored ones in parallel.
    fn fetch(&mut self, pages: &[usize]) -> Result<()> {
        let room = (self.resident + pages.len()).saturating_sub(self.capacity);
        if room > 0 {
            self.evict(room)?;
        }
        let (s3, key, upload, slots, wb) =
            (&self.s3, &self.key, &self.upload, &self.slots, &self.wb);
        let fetched = par(self.workers, pages, |&p| {
            if let Some(data) = wb.get(p) {
                return Ok(Some(data.to_vec()));
            }
            if slots[p].stored {
                s3.get_part(key, upload, p + 1, None)
            } else {
                Ok(None)
            }
        })?;
        for (&p, data) in pages.iter().zip(fetched) {
            let len = self.page_len(p);
            self.slots[p].data = Some(data.unwrap_or_else(|| vec![0; len]).into_boxed_slice());
            self.resident += 1;
        }
        Ok(())
    }

    fn fault(&mut self, page: usize) -> Result<()> {
        self.streak = if self.last_fault.is_some_and(|last| page == last + 1) {
            self.streak + 1
        } else {
            0
        };
        self.last_fault = Some(page);
        let window = if self.streak >= 2 {
            self.readahead.min(self.capacity)
        } else {
            1
        };
        let pages: Vec<usize> = (page..(page + window).min(self.slots.len()))
            .filter(|&p| self.slots[p].data.is_none())
            .collect();
        if let Some(&last) = pages.last() {
            self.last_fault = Some(last);
        }
        self.fetch(&pages)
    }

    fn page_mut(&mut self, page: usize) -> Result<&mut Slot> {
        if self.slots[page].data.is_none() {
            self.fault(page)?;
        }
        self.tick += 1;
        let slot = &mut self.slots[page];
        slot.used = self.tick;
        Ok(slot)
    }

    pub fn read(&mut self, mut addr: usize, out: &mut [u8]) -> Result<()> {
        assert!(addr + out.len() <= self.size, "read past the end");
        let mut done = 0;
        while done < out.len() {
            let (page, off) = (addr / self.page_size, addr % self.page_size);
            let take = (out.len() - done).min(self.page_size - off);
            let dst = &mut out[done..done + take];
            // Fast path: the page is resident.
            self.tick += 1;
            let slot = &mut self.slots[page];
            if let Some(data) = &slot.data {
                slot.used = self.tick;
                dst.copy_from_slice(&data[off..off + take]);
            } else {
                self.read_miss(page, off, dst)?;
            }
            done += take;
            addr += take;
        }
        Ok(())
    }

    /// A read of a page that is not resident. A small read fetches just its bytes with a ranged
    /// GetPart the first time; a second miss on the page (or a large read) pulls the page in.
    #[cold]
    #[inline(never)]
    fn read_miss(&mut self, page: usize, off: usize, dst: &mut [u8]) -> Result<()> {
        let slot = &mut self.slots[page];
        if dst.len() <= RANGED_MAX && slot.ranged == 0 {
            slot.ranged = 1;
            if !slot.stored {
                dst.fill(0);
                return Ok(());
            }
            if let Some(data) = self.wb.get(page) {
                dst.copy_from_slice(&data[off..off + dst.len()]);
                return Ok(());
            }
            let range = format!("bytes={off}-{}", off + dst.len() - 1);
            match self
                .s3
                .get_part(&self.key, &self.upload, page + 1, Some(&range))?
            {
                Some(bytes) => dst.copy_from_slice(&bytes),
                None => dst.fill(0),
            }
            return Ok(());
        }
        let len = dst.len();
        let slot = self.page_mut(page)?;
        dst.copy_from_slice(&slot.data.as_ref().expect("resident")[off..off + len]);
        Ok(())
    }

    pub fn write(&mut self, mut addr: usize, data: &[u8]) -> Result<()> {
        assert!(addr + data.len() <= self.size, "write past the end");
        let mut done = 0;
        while done < data.len() {
            let (page, off) = (addr / self.page_size, addr % self.page_size);
            let take = (data.len() - done).min(self.page_size - off);
            let slot = self.page_mut(page)?;
            slot.data.as_mut().expect("resident")[off..off + take]
                .copy_from_slice(&data[done..done + take]);
            slot.dirty = true;
            done += take;
            addr += take;
        }
        Ok(())
    }

    /// Write every dirty page back and wait for all uploads, queued ones included.
    pub fn flush(&mut self) -> Result<()> {
        for p in 0..self.slots.len() {
            if self.slots[p].dirty {
                let data: Arc<[u8]> =
                    Arc::from(&self.slots[p].data.as_ref().expect("dirty is resident")[..]);
                self.wb.submit(p, data)?;
                self.slots[p].dirty = false;
                self.slots[p].stored = true;
            }
        }
        self.wb.drain()
    }

    /// Flush, then forget every resident page: the next access of each is a cold read.
    pub fn drop_cache(&mut self) -> Result<()> {
        self.flush()?;
        for slot in &mut self.slots {
            slot.data = None;
            slot.ranged = 0;
        }
        self.resident = 0;
        self.last_fault = None;
        self.streak = 0;
        Ok(())
    }

    pub fn free(self) -> Result<()> {
        self.wb.drain()?;
        self.s3.abort(&self.key, &self.upload)
    }
}
