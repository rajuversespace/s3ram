//! The s3ram harness phases (rust/bench/harness/src/main.rs, `run_once`) run against a rival:
//! one round, one JSON line with the same keys; a metric the rival cannot express is `null`.
//!
//! `--backend file`: a file (s3backer's FUSE file) through pread/pwrite; flush is fsync, and
//! `--drop-cmd` (a remount) runs between cold phases so nothing is cached client-side.
//! `--backend mmapurl`: a read-only userfaultfd mapping of an S3 object (libmmapurl.so, loaded at
//! run time); drop cache is unmap + map again. The object must hold `gen`'s bytes.
//! `gen --out FILE`: write the bytes every backend starts from (for uploading to mmapurl's object).
//!
//! Keep the phases in step with the harness: same seed, sizes, addresses and order.

use serde_json::{Map, Value, json};
use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::fs::{File, OpenOptions};
use std::os::fd::IntoRawFd;
use std::os::unix::fs::FileExt;
use std::process::Command;
use std::time::Instant;

const MIB: usize = 1 << 20;
const HOT_ADDRS: usize = 2_000_000;

struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }
}

fn arg(name: &str, default: &str) -> String {
    let args: Vec<String> = std::env::args().collect();
    args.iter()
        .position(|a| a == name)
        .and_then(|i| args.get(i + 1))
        .cloned()
        .unwrap_or_else(|| default.into())
}

trait Mem {
    fn writable(&self) -> bool;
    fn read(&mut self, addr: usize, out: &mut [u8]);
    fn write(&mut self, addr: usize, data: &[u8]);
    fn flush(&mut self);
    fn drop_cache(&mut self);
}

/// A file read and written with positional I/O; `drop_cmd` makes its cache cold.
struct FileMem {
    path: String,
    drop_cmd: String,
    file: File,
}

impl FileMem {
    fn open(path: &str) -> File {
        OpenOptions::new()
            .read(true)
            .write(true)
            .open(path)
            .unwrap_or_else(|e| panic!("open {path}: {e}"))
    }
}

impl FileMem {
    /// Close with the error checked (dropping a File ignores close's result).
    fn close(&mut self) {
        let old = std::mem::replace(&mut self.file, File::open("/dev/null").expect("/dev/null"));
        // SAFETY: the fd is owned by `old`, which into_raw_fd gives up; closed exactly once.
        let rc = unsafe { libc::close(old.into_raw_fd()) };
        assert_eq!(rc, 0, "close: {}", std::io::Error::last_os_error());
    }
}

impl Mem for FileMem {
    fn writable(&self) -> bool {
        true
    }
    fn read(&mut self, addr: usize, out: &mut [u8]) {
        self.file.read_exact_at(out, addr as u64).expect("pread");
    }
    fn write(&mut self, addr: usize, data: &[u8]) {
        self.file.write_all_at(data, addr as u64).expect("pwrite");
    }
    /// fsync, then close and reopen: s3backer's fsync is a no-op, its FUSE flush (sent on
    /// close) is what waits until every dirty block is written to S3.
    fn flush(&mut self) {
        self.file.sync_all().expect("fsync");
        self.close();
        self.file = Self::open(&self.path);
    }
    fn drop_cache(&mut self) {
        self.flush();
        // close before the remount: an open file keeps the mount busy
        self.close();
        let ok = Command::new("sh")
            .args(["-c", &self.drop_cmd])
            .status()
            .expect("drop-cmd")
            .success();
        assert!(ok, "drop-cmd failed: {}", self.drop_cmd);
        self.file = Self::open(&self.path);
    }
}

type MapFn = unsafe extern "C" fn(*const c_char, *mut usize, *mut c_int) -> *const c_void;
type UnmapFn = unsafe extern "C" fn(*const c_void) -> c_int;
type ErrStrFn = unsafe extern "C" fn(c_int) -> *const c_char;

/// mmapurl's C API: `mmap_s3`, `munmap_s3`, `mmap_s3_errstr` (src/mmapurl.h).
struct MmapUrl {
    url: CString,
    map: MapFn,
    unmap: UnmapFn,
    errstr: ErrStrFn,
    ptr: *const u8,
    size: usize,
}

impl MmapUrl {
    fn load(lib: &str, url: &str) -> Self {
        let clib = CString::new(lib).unwrap();
        // SAFETY: dlopen/dlsym with NUL-terminated names; the symbols have the C signatures above.
        unsafe {
            let h = libc::dlopen(clib.as_ptr(), libc::RTLD_NOW);
            assert!(!h.is_null(), "dlopen {lib} failed");
            let sym = |name: &CStr| {
                let p = libc::dlsym(h, name.as_ptr());
                assert!(!p.is_null(), "dlsym {name:?} failed");
                p
            };
            let mut m = MmapUrl {
                url: CString::new(url).unwrap(),
                map: std::mem::transmute::<*mut c_void, MapFn>(sym(c"mmap_s3")),
                unmap: std::mem::transmute::<*mut c_void, UnmapFn>(sym(c"munmap_s3")),
                errstr: std::mem::transmute::<*mut c_void, ErrStrFn>(sym(c"mmap_s3_errstr")),
                ptr: std::ptr::null(),
                size: 0,
            };
            m.remap();
            m
        }
    }

    fn remap(&mut self) {
        // SAFETY: ptr came from mmap_s3 and is not used after munmap_s3.
        unsafe {
            if !self.ptr.is_null() {
                assert_eq!((self.unmap)(self.ptr.cast()), 0, "munmap_s3");
            }
            let mut err: c_int = 0;
            let p = (self.map)(self.url.as_ptr(), &mut self.size, &mut err);
            assert!(
                err == 0 && p != libc::MAP_FAILED,
                "mmap_s3: {:?}",
                CStr::from_ptr((self.errstr)(err))
            );
            self.ptr = p.cast();
        }
    }
}

impl Mem for MmapUrl {
    fn writable(&self) -> bool {
        false
    }
    fn read(&mut self, addr: usize, out: &mut [u8]) {
        assert!(addr + out.len() <= self.size);
        // SAFETY: in bounds of the live mapping; a touch faults the page in from S3.
        unsafe { std::ptr::copy_nonoverlapping(self.ptr.add(addr), out.as_mut_ptr(), out.len()) };
    }
    fn write(&mut self, _: usize, _: &[u8]) {
        unreachable!("mmapurl is read-only");
    }
    fn flush(&mut self) {}
    fn drop_cache(&mut self) {
        self.remap();
    }
}

fn shadow_bytes(rng: &mut Rng, size: usize) -> Vec<u8> {
    (0..size).map(|_| rng.next() as u8).collect()
}

/// The harness's `run_once`; write phases are skipped (null) when the memory is read-only.
fn run_once(
    ram: &mut dyn Mem,
    size: usize,
    page: usize,
    cache: usize,
    rep: usize,
    hot_ops: usize,
) -> Map<String, Value> {
    let mut m = Map::new();
    let w = ram.writable();
    let mut rng = Rng(0x5EED_1716 + rep as u64);
    let shadow = shadow_bytes(&mut rng, size);

    if w {
        let t = Instant::now();
        for a in (0..size).step_by(MIB) {
            ram.write(a, &shadow[a..(a + MIB).min(size)]);
        }
        ram.flush();
        m.insert(
            "seq_write".into(),
            json!(size as f64 / MIB as f64 / t.elapsed().as_secs_f64()),
        );
    } else {
        m.insert("seq_write".into(), Value::Null);
    }

    ram.drop_cache();
    let mut buf = vec![0u8; MIB];
    let t = Instant::now();
    for a in (0..size).step_by(MIB) {
        let n = MIB.min(size - a);
        ram.read(a, &mut buf[..n]);
        assert_eq!(
            &buf[..n],
            &shadow[a..a + n],
            "cold seq read mismatch at {a:#x}"
        );
    }
    m.insert(
        "cold_seq_read".into(),
        json!(size as f64 / MIB as f64 / t.elapsed().as_secs_f64()),
    );

    let mut lat = Vec::new();
    let mut b4 = [0u8; 4096];
    for _ in 0..200 {
        ram.drop_cache();
        let a = rng.below(size - 4096);
        let t = Instant::now();
        ram.read(a, &mut b4);
        lat.push(t.elapsed().as_secs_f64() * 1e6);
        assert_eq!(&b4[..], &shadow[a..a + 4096], "cold 4k mismatch at {a:#x}");
    }
    lat.sort_by(f64::total_cmp);
    m.insert("cold_4k_p50".into(), json!(lat[lat.len() / 2]));
    m.insert("cold_4k_p99".into(), json!(lat[lat.len() * 99 / 100]));

    let ops = 2000;
    let t = Instant::now();
    for _ in 0..ops {
        let a = rng.below(size - 4096);
        ram.read(a, &mut b4);
        assert_eq!(&b4[..], &shadow[a..a + 4096], "mixed mismatch at {a:#x}");
    }
    m.insert(
        "mixed_4k".into(),
        json!(t.elapsed().as_secs_f64() * 1e6 / ops as f64),
    );

    let hot_bytes = (cache * page).min(size);
    let mut one = [0u8; 1];
    for a in (0..hot_bytes).step_by(page) {
        ram.read(a, &mut one);
    }
    let mut shadow = shadow;
    // the harness's 2M addresses, so the rng state (evict-write addresses) matches; time a prefix
    let all: Vec<usize> = (0..HOT_ADDRS).map(|_| rng.below(hot_bytes)).collect();
    let addrs = &all[..hot_ops.min(HOT_ADDRS)];
    let hot_ops = addrs.len();
    let mut best_read = f64::MAX;
    let mut best_write = f64::MAX;
    for _ in 0..5 {
        let t = Instant::now();
        let mut sink = 0u64;
        for &a in addrs {
            ram.read(a, &mut one);
            sink = sink.wrapping_add(one[0] as u64);
        }
        best_read = best_read.min(t.elapsed().as_secs_f64() * 1e9 / hot_ops as f64);
        std::hint::black_box(sink);
        if w {
            let t = Instant::now();
            for (i, &a) in addrs.iter().enumerate() {
                ram.write(a, &[i as u8]);
            }
            best_write = best_write.min(t.elapsed().as_secs_f64() * 1e9 / hot_ops as f64);
        }
    }
    m.insert("hot_read_1b".into(), json!(best_read));
    m.insert(
        "hot_write_1b".into(),
        if w { json!(best_write) } else { Value::Null },
    );
    if w {
        for (i, &a) in addrs.iter().enumerate() {
            shadow[a] = i as u8;
        }
    }
    let reps = 200;
    let mut best_copy = 0f64;
    for _ in 0..5 {
        let t = Instant::now();
        for i in 0..reps {
            let a = (i % (hot_bytes / MIB).max(1)) * MIB;
            let len = MIB.min(hot_bytes - a);
            ram.read(a, &mut buf[..len]);
        }
        best_copy = best_copy
            .max(reps as f64 * MIB as f64 / (1u64 << 30) as f64 / t.elapsed().as_secs_f64());
    }
    m.insert("hot_copy_1mib".into(), json!(best_copy));

    if w {
        for a in (0..hot_bytes).step_by(page) {
            ram.write(a, &[shadow[a]]);
        }
        let mut lat = Vec::new();
        for i in 0..200 {
            let a = hot_bytes + rng.below(size - hot_bytes);
            let t = Instant::now();
            ram.write(a, &[i as u8]);
            lat.push(t.elapsed().as_secs_f64() * 1e6);
            shadow[a] = i as u8;
        }
        lat.sort_by(f64::total_cmp);
        m.insert("evict_write_p50".into(), json!(lat[lat.len() / 2]));
    } else {
        m.insert("evict_write_p50".into(), Value::Null);
    }

    ram.drop_cache();
    for a in (0..size).step_by(MIB) {
        let n = MIB.min(size - a);
        ram.read(a, &mut buf[..n]);
        assert_eq!(
            &buf[..n],
            &shadow[a..a + n],
            "final verify mismatch at {a:#x}"
        );
    }
    m
}

fn main() {
    let size = arg("--size-mib", "256").parse::<usize>().unwrap() * MIB;
    let page = arg("--page-kib", "1024").parse::<usize>().unwrap() * 1024;
    let cache = arg("--cache-pages", "64").parse::<usize>().unwrap();
    let rep = arg("--rep", "0").parse::<usize>().unwrap();
    let hot_ops = arg("--hot-ops", "2000000").parse::<usize>().unwrap();

    if std::env::args().nth(1).as_deref() == Some("gen") {
        let bytes = shadow_bytes(&mut Rng(0x5EED_1716 + rep as u64), size);
        std::fs::write(arg("--out", "rivals-data.bin"), bytes).expect("write --out");
        return;
    }

    let mut ram: Box<dyn Mem> = match arg("--backend", "file").as_str() {
        "file" => {
            let path = arg("--path", "");
            let file = FileMem::open(&path);
            Box::new(FileMem {
                path,
                drop_cmd: arg("--drop-cmd", "true"),
                file,
            })
        }
        "mmapurl" => Box::new(MmapUrl::load(
            &arg("--lib", "libmmapurl.so"),
            &arg("--url", ""),
        )),
        other => panic!("unknown --backend {other}"),
    };
    let m = run_once(ram.as_mut(), size, page, cache, rep, hot_ops);
    println!("{}", Value::Object(m));
}
