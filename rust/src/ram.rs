//! Paged RAM over one unfinished multipart upload: page `p` is part `p + 1`.
//!
//! Resident pages live in local memory; a miss fetches the page with GetPart, an evicted dirty
//! page goes back with UploadPart in the background. A write to a page that is not resident does
//! not fetch it: the page becomes resident as a *partial* page with only the written ranges
//! valid, and the stored bytes are merged in later (on eviction or flush, or at once if a read
//! needs an unwritten byte). Whole and partial pages live in separate fields so the hot paths
//! test one thing, as before partial pages existed.

use crate::client::{Result, S3};
use crate::prefetch::Prefetcher;
use crate::writeback::{Ranges, WriteBack, overlay};
use std::sync::Arc;

/// Largest read served by a ranged GetPart instead of a whole-page fault.
const RANGED_MAX: usize = 64 * 1024;

/// A page written without being fetched: only `valid` ranges of `data` hold real bytes.
struct Partial {
    data: Box<[u8]>,
    valid: Ranges,
}

struct Slot {
    /// The whole page, when resident and whole.
    data: Option<Box<[u8]>>,
    /// The page, when resident but only partly known. Never set together with `data`.
    partial: Option<Box<Partial>>,
    dirty: bool,
    stored: bool,
    used: u64,
    /// Small reads served by a ranged GetPart since the page was last resident.
    ranged: u8,
    /// Bumped whenever the page's bytes may have changed since a background fetch could have
    /// started: a prefetched copy with an older generation is stale.
    generation: u32,
}

impl Slot {
    fn resident(&self) -> bool {
        self.data.is_some() || self.partial.is_some()
    }
}

pub struct PagedRam {
    s3: Arc<S3>,
    key: String,
    upload: String,
    pub page_size: usize,
    /// `page_size` is a power of two: page = addr >> shift, offset = addr & mask (no division).
    page_shift: u32,
    page_mask: usize,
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
    wb: Arc<WriteBack>,
    pf: Prefetcher,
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

/// Add `[s, e)` to sorted, disjoint `ranges`, merging overlaps and neighbours.
fn add_range(ranges: &mut Ranges, s: usize, e: usize) {
    let (mut s, mut e) = (s, e);
    ranges.retain(|&(a, b)| {
        if b < s || a > e {
            true
        } else {
            s = s.min(a);
            e = e.max(b);
            false
        }
    });
    let at = ranges.partition_point(|&(a, _)| a < s);
    ranges.insert(at, (s, e));
}

fn covers(ranges: &Ranges, s: usize, e: usize) -> bool {
    ranges.iter().any(|&(a, b)| a <= s && e <= b)
}

impl PagedRam {
    pub fn new(
        s3: Arc<S3>,
        key: &str,
        size: usize,
        page_size: usize,
        capacity: usize,
    ) -> Result<Self> {
        assert!(
            page_size.is_power_of_two(),
            "page size must be a power of two"
        );
        let pages = size.div_ceil(page_size);
        assert!(
            pages <= 10_000,
            "{pages} pages; a multipart upload holds at most 10,000 parts"
        );
        let upload = s3.create_upload(key)?;
        let wb = Arc::new(WriteBack::new(
            s3.clone(),
            key.to_string(),
            upload.clone(),
            16,
            64,
        ));
        let pf = Prefetcher::new(s3.clone(), wb.clone(), key.to_string(), upload.clone(), 16);
        let slots = (0..pages)
            .map(|_| Slot {
                data: None,
                partial: None,
                dirty: false,
                stored: false,
                used: 0,
                ranged: 0,
                generation: 0,
            })
            .collect();
        Ok(Self {
            s3,
            key: key.into(),
            upload,
            page_size,
            page_shift: page_size.trailing_zeros(),
            page_mask: page_size - 1,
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
            pf,
        })
    }

    fn page_len(&self, page: usize) -> usize {
        self.page_size.min(self.size - page * self.page_size)
    }

    /// Queue `buf` as page `page`'s bytes for upload; `partial` carries the valid ranges of a
    /// page written without being fetched (merged with the stored part by the uploader).
    fn submit(&self, page: usize, buf: Vec<u8>, partial: Option<Ranges>) -> Result<()> {
        let merge = partial.map(|ranges| (ranges, self.slots[page].stored));
        self.wb.submit(page, Arc::new(buf), merge)
    }

    /// Evict the `n` least recently used pages; dirty ones go to the background uploaders,
    /// their buffers moved, not copied.
    fn evict(&mut self, n: usize) -> Result<()> {
        let mut resident: Vec<usize> = (0..self.slots.len())
            .filter(|&p| self.slots[p].resident())
            .collect();
        resident.sort_unstable_by_key(|&p| self.slots[p].used);
        resident.truncate(n);
        for p in resident {
            let data = self.slots[p].data.take();
            let partial = self.slots[p].partial.take();
            if self.slots[p].dirty {
                match (data, partial) {
                    (Some(d), _) => self.submit(p, d.into_vec(), None)?,
                    (None, Some(part)) => {
                        let Partial { data, valid } = *part;
                        self.submit(p, data.into_vec(), Some(valid))?;
                    }
                    (None, None) => unreachable!("a resident page"),
                }
                self.slots[p].dirty = false;
                self.slots[p].stored = true;
                self.slots[p].generation = self.slots[p].generation.wrapping_add(1);
            }
            self.resident -= 1;
        }
        Ok(())
    }

    fn make_room(&mut self, pages: usize) -> Result<()> {
        let room = (self.resident + pages).saturating_sub(self.capacity);
        if room > 0 {
            self.evict(room)?;
        }
        Ok(())
    }

    /// Bring `pages` (none resident) in: a prefetched copy is used if its generation still
    /// matches, the rest are fetched in parallel.
    fn fetch(&mut self, pages: &[usize]) -> Result<()> {
        self.make_room(pages.len())?;
        let mut have: Vec<(usize, Option<Vec<u8>>)> = Vec::with_capacity(pages.len());
        let mut need = Vec::new();
        for &p in pages {
            match self.pf.take(p) {
                Some((generation, Ok(data))) if generation == self.slots[p].generation => {
                    have.push((p, data))
                }
                _ => need.push(p),
            }
        }
        let (s3, key, upload, slots, wb) =
            (&self.s3, &self.key, &self.upload, &self.slots, &self.wb);
        let fetched = par(self.workers, &need, |&p| {
            if let Some(data) = wb.get(p) {
                return Ok(Some(data.to_vec()));
            }
            if slots[p].stored {
                s3.get_part(key, upload, p + 1, None)
            } else {
                Ok(None)
            }
        })?;
        have.extend(need.into_iter().zip(fetched));
        for (p, data) in have {
            let len = self.page_len(p);
            let slot = &mut self.slots[p];
            slot.data = Some(data.unwrap_or_else(|| vec![0; len]).into_boxed_slice());
            slot.generation = slot.generation.wrapping_add(1);
            self.resident += 1;
        }
        Ok(())
    }

    /// Fetch `page`. After two sequential faults, keep the next `readahead` pages on their way
    /// in the background, so a sequential reader finds each one already fetched.
    fn fault(&mut self, page: usize) -> Result<()> {
        self.streak = if self.last_fault.is_some_and(|last| page == last + 1) {
            self.streak + 1
        } else {
            0
        };
        self.last_fault = Some(page);
        self.fetch(&[page])?;
        if self.streak >= 2 {
            let end = (page + 1 + self.readahead).min(self.slots.len());
            for q in page + 1..end {
                if self.pf.queued() >= 2 * self.readahead {
                    break;
                }
                // Skip resident pages, partial ones included: their bytes are newer than storage.
                let slot = &self.slots[q];
                if !slot.resident() && slot.stored {
                    self.pf.request(q, slot.generation);
                }
            }
        }
        Ok(())
    }

    /// Make a partial page whole: stored bytes under, written ranges over.
    fn complete(&mut self, page: usize) -> Result<()> {
        let partial = self.slots[page].partial.take().expect("partial");
        let len = self.page_len(page);
        let mut base = if let Some(data) = self.wb.get(page) {
            data.to_vec()
        } else if self.slots[page].stored {
            self.s3
                .get_part(&self.key, &self.upload, page + 1, None)?
                .unwrap_or_default()
        } else {
            Vec::new()
        };
        base.resize(len, 0);
        overlay(&mut base, &partial.data, &partial.valid);
        self.slots[page].data = Some(base.into_boxed_slice());
        Ok(())
    }

    pub fn read(&mut self, mut addr: usize, out: &mut [u8]) -> Result<()> {
        assert!(addr + out.len() <= self.size, "read past the end");
        let mut done = 0;
        while done < out.len() {
            let (page, off) = (addr >> self.page_shift, addr & self.page_mask);
            let take = (out.len() - done).min(self.page_size - off);
            let dst = &mut out[done..done + take];
            // Fast path: the page is resident and whole.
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

    /// A read of a page that is partial or not resident. A partial page serves a read inside its
    /// written ranges and is completed from storage for any other. A small read of a page not
    /// resident fetches just its bytes with a ranged GetPart the first time; a second miss on the
    /// page (or a large read) pulls the page in.
    #[cold]
    #[inline(never)]
    fn read_miss(&mut self, page: usize, off: usize, dst: &mut [u8]) -> Result<()> {
        let end = off + dst.len();
        if let Some(p) = &self.slots[page].partial {
            if covers(&p.valid, off, end) {
                dst.copy_from_slice(&p.data[off..end]);
                self.slots[page].used = self.tick;
                return Ok(());
            }
            self.complete(page)?;
        } else {
            let slot = &mut self.slots[page];
            if dst.len() <= RANGED_MAX && slot.ranged == 0 {
                slot.ranged = 1;
                if !slot.stored {
                    dst.fill(0);
                    return Ok(());
                }
                if let Some(data) = self.wb.get(page) {
                    dst.copy_from_slice(&data[off..end]);
                    return Ok(());
                }
                let range = format!("bytes={off}-{}", end - 1);
                match self
                    .s3
                    .get_part(&self.key, &self.upload, page + 1, Some(&range))?
                {
                    Some(bytes) => dst.copy_from_slice(&bytes),
                    None => dst.fill(0),
                }
                return Ok(());
            }
            self.fault(page)?;
        }
        let slot = &mut self.slots[page];
        slot.used = self.tick;
        dst.copy_from_slice(&slot.data.as_ref().expect("resident")[off..end]);
        Ok(())
    }

    pub fn write(&mut self, mut addr: usize, data: &[u8]) -> Result<()> {
        assert!(addr + data.len() <= self.size, "write past the end");
        let mut done = 0;
        while done < data.len() {
            let (page, off) = (addr >> self.page_shift, addr & self.page_mask);
            let take = (data.len() - done).min(self.page_size - off);
            let src = &data[done..done + take];
            // Fast path: the page is resident and whole.
            self.tick += 1;
            let slot = &mut self.slots[page];
            if let Some(d) = &mut slot.data {
                slot.used = self.tick;
                d[off..off + take].copy_from_slice(src);
                slot.dirty = true;
            } else {
                self.write_miss(page, off, src)?;
            }
            done += take;
            addr += take;
        }
        Ok(())
    }

    /// A write to a page that is partial or not resident. A page not resident is not fetched:
    /// it is taken whole from an in-flight upload, as zeros if it was never stored, or else made
    /// partial with only this write's range valid.
    #[cold]
    #[inline(never)]
    fn write_miss(&mut self, page: usize, off: usize, src: &[u8]) -> Result<()> {
        if !self.slots[page].resident() {
            self.make_room(1)?;
            let len = self.page_len(page);
            match self.wb.get(page) {
                Some(data) => self.slots[page].data = Some(data.to_vec().into_boxed_slice()),
                None if !self.slots[page].stored => {
                    self.slots[page].data = Some(vec![0; len].into_boxed_slice());
                }
                None => {
                    self.slots[page].partial = Some(Box::new(Partial {
                        data: vec![0; len].into_boxed_slice(),
                        valid: Vec::new(),
                    }));
                }
            }
            self.slots[page].generation = self.slots[page].generation.wrapping_add(1);
            self.resident += 1;
        }
        let end = off + src.len();
        let slot = &mut self.slots[page];
        slot.used = self.tick;
        slot.dirty = true;
        if let Some(d) = &mut slot.data {
            d[off..end].copy_from_slice(src);
        } else {
            let p = slot.partial.as_mut().expect("resident");
            p.data[off..end].copy_from_slice(src);
            add_range(&mut p.valid, off, end);
        }
        Ok(())
    }

    /// Write every dirty page back and wait for all uploads, queued ones included.
    pub fn flush(&mut self) -> Result<()> {
        for p in 0..self.slots.len() {
            if self.slots[p].dirty {
                // The page stays resident, so its bytes are copied.
                let (buf, partial) = match (&self.slots[p].data, &self.slots[p].partial) {
                    (Some(d), _) => (d.to_vec(), None),
                    (None, Some(part)) => (part.data.to_vec(), Some(part.valid.clone())),
                    (None, None) => unreachable!("dirty is resident"),
                };
                self.submit(p, buf, partial)?;
                self.slots[p].dirty = false;
                self.slots[p].stored = true;
            }
        }
        self.wb.drain()
    }

    /// Flush, then forget every resident page: the next access of each is a cold read.
    pub fn drop_cache(&mut self) -> Result<()> {
        self.flush()?;
        self.pf.clear();
        for slot in &mut self.slots {
            slot.data = None;
            slot.partial = None;
            slot.ranged = 0;
        }
        self.resident = 0;
        self.last_fault = None;
        self.streak = 0;
        Ok(())
    }

    pub fn free(self) -> Result<()> {
        self.pf.clear();
        self.wb.drain()?;
        self.s3.abort(&self.key, &self.upload)
    }
}
