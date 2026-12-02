//! 把 `AttachmentId` 翻译成本地 `.dat` 路径。
//!
//! 流程：
//!   1. `chat` username → `ChatName2Id.rowid`（资源库）
//!   2. `(chat_id, local_id)` + `ORDER BY message_create_time DESC LIMIT 1` →
//!      `MessageResourceInfo.packed_info`
//!   3. 从 `packed_info` (protobuf) 提取 32 字节 ASCII hex MD5
//!   4. 在 `<wxchat_base>/msg/attach/<md5(chat)>/<YYYY-MM>/Img/<md5>[_t|_h].dat`
//!      下找对应文件，按 full > _h > _t 优先级选一个
//!
//! `<wxchat_base>` 由 daemon 已知（同 `db_dir` 的父目录），路径 layout 平台差异：
//! - Linux: `~/Documents/xwechat_files/<wxid>`
//! - macOS: `~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<wxid>`
//!   ⚠️  msg/attach/... 子树 layout 待我用真实账号验证；上游 docstring 只写了 Windows
//! - Windows: `<root>\xwechat_files\<wxid>`（root 从 `%APPDATA%\Tencent\xwechat\config\*.ini` 读）

use anyhow::{anyhow, Context, Result};
use chrono::TimeZone;
use rusqlite::Connection;
use std::path::{Path, PathBuf};

use super::AttachmentId;

/// 单条 attachment 在资源库 + 本地 attach 树下的解析结果。
#[derive(Debug, Clone)]
pub struct ResolvedAttachment {
    pub id: AttachmentId,
    /// 从 `packed_info` 提取出的资源 MD5（小写 hex）
    pub md5: String,
    /// 命中的本地 .dat 路径（按 full > _h > _t 优先级选一个）
    pub dat_path: PathBuf,
    /// 文件 size（字节）
    pub size: u64,
}

/// 仅 schema lookup（不去找本地 .dat）。
/// 用于 `wx attachments` 列表时填 `md5` 字段——文件可能根本不在本地。
#[derive(Debug, Clone)]
pub struct AttachmentMetadata {
    pub md5: String,
}

/// 用 `(chat, local_id)` 查 message_resource.db 拿 file md5。
///
/// 调用方传已经解密好的 `message_resource.db` 路径（由 daemon 的 `DBCache` 准备）。
/// 同步函数 — caller 在 `spawn_blocking` 里跑。
pub fn lookup_md5_blocking(
    resource_db_path: &Path,
    chat: &str,
    local_id: i64,
    create_time: i64,
    msg_local_type_lo32: i64,
) -> Result<Option<AttachmentMetadata>> {
    let conn = Connection::open_with_flags(
        resource_db_path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    )
    .with_context(|| format!("打开 message_resource.db {:?}", resource_db_path))?;

    // 1) ChatName2Id: user_name -> rowid
    let chat_id: Option<i64> = conn
        .query_row(
            "SELECT rowid FROM ChatName2Id WHERE user_name = ?1",
            [chat],
            |row| row.get(0),
        )
        .ok();
    let Some(chat_id) = chat_id else {
        return Ok(None);
    };

    // 2) MessageResourceInfo:
    //    同 chat 内 local_id 会复用，所以先用 create_time 精确命中；
    //    若资源库里的时间戳跟 message_N.db 不完全对齐，再 fallback 到“同 local_id/type 取最新”
    //    message_local_type 高 32 bit 是版本/会话 flag，低 32 bit 才是真实类型
    let packed_exact: Option<Vec<u8>> = conn
        .query_row(
            "SELECT packed_info FROM MessageResourceInfo
             WHERE chat_id = ?1
               AND message_local_id = ?2
               AND (message_local_type = ?3 OR message_local_type % 4294967296 = ?3)
               AND message_create_time = ?4
             ORDER BY rowid DESC
             LIMIT 1",
            rusqlite::params![chat_id, local_id, msg_local_type_lo32, create_time],
            |row| row.get(0),
        )
        .ok();

    let packed: Option<Vec<u8>> = packed_exact.or_else(|| conn
        .query_row(
            "SELECT packed_info FROM MessageResourceInfo
             WHERE chat_id = ?1
               AND message_local_id = ?2
               AND (message_local_type = ?3 OR message_local_type % 4294967296 = ?3)
             ORDER BY message_create_time DESC
             LIMIT 1",
            rusqlite::params![chat_id, local_id, msg_local_type_lo32],
            |row| row.get(0),
        )
        .ok());

    let Some(blob) = packed else {
        return Ok(None);
    };
    Ok(extract_md5_from_packed_info(&blob).map(|md5| AttachmentMetadata { md5 }))
}

/// 从 `MessageResourceInfo.packed_info` (protobuf) 提取 32 字节 ASCII hex md5。
///
/// 主路径：搜 4 字节 marker `12 22 0a 20`（field=2 LEN, length=34, sub field=1 LEN, length=32），
/// 紧跟 32 字节 ASCII hex。
/// Fallback：扫整个 blob 找连续 32 字节合法 hex 字符。
pub fn extract_md5_from_packed_info(blob: &[u8]) -> Option<String> {
    const MARKER: &[u8; 4] = &[0x12, 0x22, 0x0A, 0x20];

    // 主路径
    if let Some(pos) = find_subslice(blob, MARKER) {
        let start = pos + MARKER.len();
        if start + 32 <= blob.len() {
            if let Ok(s) = std::str::from_utf8(&blob[start..start + 32]) {
                if s.chars().all(|c| c.is_ascii_hexdigit()) {
                    return Some(s.to_ascii_lowercase());
                }
            }
        }
    }

    // Fallback：连续 32 字节合法 hex
    if blob.len() >= 32 {
        for start in 0..=blob.len() - 32 {
            let chunk = &blob[start..start + 32];
            if let Ok(s) = std::str::from_utf8(chunk) {
                if s.chars().all(|c| c.is_ascii_hexdigit()) {
                    return Some(s.to_ascii_lowercase());
                }
            }
        }
    }
    None
}

/// 简单的子串扫描（避免拉 memchr/memmem 依赖；blob 通常 < 1KB）
fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || needle.len() > haystack.len() {
        return None;
    }
    haystack
        .windows(needle.len())
        .position(|w| w == needle)
}

/// 在 `<attach_root>/<md5(chat)>/<YYYY-MM>/Img/<md5>[_t|_h].dat` 下找文件。
///
/// 优先级：full > `_h`（HD thumbnail）> `_t`（thumbnail）。返回最优的一个；
/// 找不到返回 None。
///
/// `attach_root` = `<wxchat_base>/msg/attach`。
/// `create_time` 用于先定位 `<YYYY-MM>` 子目录；找不到时再 fallback 全月份扫描，
/// 因为 WeChat 的 `YYYY-MM` 目录有时跟消息时间差 1 个月（按收到时间归档）。
pub fn find_dat_file(
    attach_root: &Path,
    chat: &str,
    file_md5: &str,
    create_time: i64,
) -> Option<PathBuf> {
    let chat_hash = format!("{:x}", md5::compute(chat.as_bytes()));
    let chat_dir = attach_root.join(&chat_hash);
    if !chat_dir.is_dir() {
        return None;
    }

    // 第一步：试 create_time 当月 + 前后各一个月（共 3 个候选目录）
    let candidates_ym: Vec<String> = three_month_candidates(create_time);
    for ym in &candidates_ym {
        let img_dir = chat_dir.join(ym).join("Img");
        if let Some(p) = pick_best_in_img_dir(&img_dir, file_md5) {
            return Some(p);
        }
    }

    // 第二步 fallback：扫整个 chat_dir 的所有月份子目录
    let entries = std::fs::read_dir(&chat_dir).ok()?;
    let mut all_months: Vec<PathBuf> = entries
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    // 已经试过的 3 个候选可以跳过，但成本极小；保留全量扫
    all_months.sort();
    for month_dir in all_months {
        let img_dir = month_dir.join("Img");
        if let Some(p) = pick_best_in_img_dir(&img_dir, file_md5) {
            return Some(p);
        }
    }
    None
}

fn pick_best_in_img_dir(img_dir: &Path, file_md5: &str) -> Option<PathBuf> {
    if !img_dir.is_dir() {
        return None;
    }
    let full = img_dir.join(format!("{}.dat", file_md5));
    if full.is_file() {
        return Some(full);
    }
    let hd = img_dir.join(format!("{}_h.dat", file_md5));
    if hd.is_file() {
        return Some(hd);
    }
    let thumb = img_dir.join(format!("{}_t.dat", file_md5));
    if thumb.is_file() {
        return Some(thumb);
    }
    None
}

/// 消息所在月 + 前后各一个月的 `YYYY-MM`（顺序：上月、当月、下月）。
/// 按日历月加减，不按 31 天：3 月 1 日减 31 天会跳过 2 月。
fn three_month_candidates(unix_ts: i64) -> Vec<String> {
    use chrono::Datelike;
    let dt = match chrono::Local.timestamp_opt(unix_ts, 0).single() {
        Some(d) => d,
        None => return Vec::new(),
    };
    let index = dt.year() as i64 * 12 + dt.month0() as i64;
    [index - 1, index, index + 1]
        .iter()
        .map(|i| format!("{:04}-{:02}", i.div_euclid(12), i.rem_euclid(12) + 1))
        .collect()
}

// ─── 文件消息本体（明文存放在 msg/file/<YYYY-MM>/ 下）─────────────────────

/// `<wxchat_base>/msg/file`：WeChat 收到的文件按月明文存放在这里。
pub fn file_root_for(wxchat_base: &Path) -> PathBuf {
    wxchat_base.join("msg").join("file")
}

/// `candidate` 是否是 `name` 本身或 WeChat 重名时存的 `stem(N).ext` 变体。
///
/// 扩展名按最后一个 `.` 切（`a.tar.gz` → `a.tar(1).gz`）；没有扩展名时是 `name(N)`；
/// 文件名开头的 `.` 不算扩展名分隔符。名字本身带括号（`report (final).pdf`）
/// 时只认末尾紧贴扩展名的 `(数字)`。
pub fn is_file_name_variant(candidate: &str, name: &str) -> bool {
    if name.is_empty() {
        return false;
    }
    if candidate == name {
        return true;
    }
    let (stem, dot_ext) = match name.rfind('.') {
        Some(i) if i > 0 => name.split_at(i),
        _ => (name, ""),
    };
    let Some(rest) = candidate
        .strip_prefix(stem)
        .and_then(|r| r.strip_suffix(dot_ext))
    else {
        return false;
    };
    match rest.strip_prefix('(').and_then(|r| r.strip_suffix(')')) {
        Some(n) => !n.is_empty() && n.chars().all(|c| c.is_ascii_digit()),
        None => false,
    }
}

/// 在 `file_root/<月>/` 下（消息所在月及前后各一个月）列出名字是 `name` 或其 `(N)` 变体的文件。
/// 结果按（月份顺序：当月优先，然后上月、下月；同月内按文件名）排好。
pub fn list_file_candidates(file_root: &Path, name: &str, create_time: i64) -> Vec<PathBuf> {
    let months = three_month_candidates(create_time);
    // 当月优先，再上月、下月
    let ordered: Vec<&String> = match months.as_slice() {
        [prev, cur, next] => vec![cur, prev, next],
        other => other.iter().collect(),
    };
    let mut out = Vec::new();
    for ym in ordered {
        let Ok(entries) = std::fs::read_dir(file_root.join(ym)) else {
            continue;
        };
        let mut hits: Vec<PathBuf> = entries
            .filter_map(|e| e.ok())
            .filter(|e| e.file_type().map(|t| t.is_file()).unwrap_or(false))
            .filter(|e| {
                e.file_name()
                    .to_str()
                    .map(|n| is_file_name_variant(n, name))
                    .unwrap_or(false)
            })
            .map(|e| e.path())
            .collect();
        hits.sort();
        out.extend(hits);
    }
    out
}

/// 选中的文件本体靠什么确认。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FileMatchedBy {
    /// 内容 md5 等于消息 XML 里的 md5
    Md5,
    /// 消息没有 md5：唯一一个大小等于 totallen 的候选（或几个候选内容完全相同）
    Size,
}

impl FileMatchedBy {
    pub fn as_str(&self) -> &'static str {
        match self {
            FileMatchedBy::Md5 => "md5",
            FileMatchedBy::Size => "size",
        }
    }
}

#[derive(Debug, Clone)]
pub struct FileBody {
    pub path: PathBuf,
    pub size: u64,
    /// 计算过的内容 md5（小写 hex）；按 md5 确认时必有
    pub md5: Option<String>,
    pub matched_by: FileMatchedBy,
}

/// 流式计算文件内容 md5（小写 hex），不把整个文件读进内存。
pub fn file_md5_hex(path: &Path) -> Result<String> {
    use std::io::Read;
    let mut f = std::fs::File::open(path).with_context(|| format!("打开 {:?}", path))?;
    let mut ctx = md5::Context::new();
    let mut buf = vec![0u8; 64 * 1024];
    loop {
        let n = f.read(&mut buf).with_context(|| format!("读取 {:?}", path))?;
        if n == 0 {
            break;
        }
        ctx.consume(&buf[..n]);
    }
    Ok(format!("{:x}", ctx.compute()))
}

/// 从候选里挑出这条文件消息的本体。
///
/// - 有 `md5`：先算大小等于 `total_len` 的候选，再算其余的，取内容 md5 相等的第一个；
/// - 没有 `md5`：大小等于 `total_len` 的候选恰好一个就取它；多个时内容必须完全相同
///   （md5 相等），否则报 ambiguous；
/// - 都对不上：报 "not downloaded"（本机 WeChat 没存这个文件）。
pub fn select_file_body(
    candidates: &[PathBuf],
    total_len: Option<u64>,
    md5: Option<&str>,
    name: &str,
) -> Result<FileBody> {
    let sized: Vec<(PathBuf, u64)> = candidates
        .iter()
        .filter_map(|p| std::fs::metadata(p).ok().map(|m| (p.clone(), m.len())))
        .collect();
    let not_found = || {
        anyhow!(
            "file not downloaded on this machine: 找不到 {:?} 的本地文件（{} 个同名候选都对不上；WeChat 只保存打开过或自动下载的文件）",
            name,
            sized.len()
        )
    };

    if let Some(want) = md5 {
        let want = want.to_ascii_lowercase();
        let (same_size, other): (Vec<_>, Vec<_>) = sized
            .iter()
            .partition(|(_, len)| total_len.map(|t| t == *len).unwrap_or(false));
        for (path, len) in same_size.into_iter().chain(other) {
            let got = file_md5_hex(path)?;
            if got == want {
                return Ok(FileBody {
                    path: path.clone(),
                    size: *len,
                    md5: Some(got),
                    matched_by: FileMatchedBy::Md5,
                });
            }
        }
        return Err(not_found());
    }

    let Some(total) = total_len else {
        return Err(anyhow!(
            "ambiguous: 消息里既没有 md5 也没有 totallen，无法确认 {:?} 的本地文件",
            name
        ));
    };
    let same: Vec<&(PathBuf, u64)> = sized.iter().filter(|(_, len)| *len == total).collect();
    match same.as_slice() {
        [] => Err(not_found()),
        [(path, len)] => Ok(FileBody {
            path: path.clone(),
            size: *len,
            md5: None,
            matched_by: FileMatchedBy::Size,
        }),
        [(first, len), rest @ ..] => {
            let h0 = file_md5_hex(first)?;
            for (p, _) in rest {
                if file_md5_hex(p)? != h0 {
                    return Err(anyhow!(
                        "ambiguous: {} 个本地文件都叫 {:?} 且大小都是 {} 字节，但内容不同，消息里没有 md5 可以区分",
                        same.len(),
                        name,
                        total
                    ));
                }
            }
            Ok(FileBody {
                path: first.clone(),
                size: *len,
                md5: Some(h0),
                matched_by: FileMatchedBy::Size,
            })
        }
    }
}

/// 把 `<wxchat_base>` （即 `db_storage` 父目录）拼成 `<base>/msg/attach`。
pub fn attach_root_for(wxchat_base: &Path) -> PathBuf {
    wxchat_base.join("msg").join("attach")
}

/// 完整流程：用 `attachment_id` 拿 md5 + 找 .dat。失败返回带具体诊断信息的 `Err`。
///
/// `resource_db_path` 由 daemon 提供（DBCache 已经解密好）；
/// `attach_root` 由 caller 拼好（`attach_root_for(wxchat_base)`）。
/// 同步函数 — caller 在 `spawn_blocking` 里跑。
pub fn resolve_blocking(
    id: &AttachmentId,
    resource_db_path: &Path,
    attach_root: &Path,
) -> Result<ResolvedAttachment> {
    let lo32_type: i64 = match id.kind {
        super::AttachmentKind::Image => 3,
        super::AttachmentKind::Voice => 34,
        super::AttachmentKind::Video => 43,
        super::AttachmentKind::File => 49,
    };

    let meta = lookup_md5_blocking(
        resource_db_path,
        &id.chat,
        id.local_id,
        id.create_time,
        lo32_type,
    )?
        .ok_or_else(|| {
            anyhow!(
                "message_resource.db 中找不到 chat={} local_id={} type={} 的资源行（可能是非附件消息或资源库未同步）",
                id.chat,
                id.local_id,
                lo32_type
            )
        })?;

    let dat_path = find_dat_file(attach_root, &id.chat, &meta.md5, id.create_time).ok_or_else(
        || {
            anyhow!(
                "找不到本地 .dat（md5={} chat={} create_time={}）— 微信可能尚未下载该附件，或附件已被清理",
                meta.md5,
                id.chat,
                id.create_time
            )
        },
    )?;
    let size = std::fs::metadata(&dat_path).map(|m| m.len()).unwrap_or(0);

    Ok(ResolvedAttachment { id: id.clone(), md5: meta.md5, dat_path, size })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extract_md5_main_path() {
        // 构造一段含 12 22 0a 20 marker 的 blob
        let mut blob = vec![0xAA, 0xBB, 0xCC];
        blob.extend_from_slice(&[0x12, 0x22, 0x0A, 0x20]);
        blob.extend_from_slice(b"deadbeefcafebabe1234567890abcdef");
        blob.extend_from_slice(&[0xFF, 0xFF]);
        assert_eq!(
            extract_md5_from_packed_info(&blob),
            Some("deadbeefcafebabe1234567890abcdef".to_string())
        );
    }

    #[test]
    fn extract_md5_fallback_no_marker() {
        // 没有 marker，但 blob 里有合法 32 字节 hex
        let mut blob = vec![0xFF, 0x00];
        blob.extend_from_slice(b"00112233445566778899aabbccddeeff");
        blob.extend_from_slice(&[0x01]);
        assert_eq!(
            extract_md5_from_packed_info(&blob),
            Some("00112233445566778899aabbccddeeff".to_string())
        );
    }

    #[test]
    fn extract_md5_uppercase_normalized_to_lower() {
        let mut blob = vec![0x12, 0x22, 0x0A, 0x20];
        blob.extend_from_slice(b"DEADBEEFCAFEBABE1234567890ABCDEF");
        // 上游/CI/本地 file md5 都是 lowercase；强制小写化避免大小写不一致导致命中失败
        assert_eq!(
            extract_md5_from_packed_info(&blob),
            Some("deadbeefcafebabe1234567890abcdef".to_string())
        );
    }

    #[test]
    fn extract_md5_returns_none_on_garbage() {
        let blob = vec![0; 16];
        assert!(extract_md5_from_packed_info(&blob).is_none());
    }

    #[test]
    fn lookup_md5_prefers_exact_create_time_over_latest_reuse() {
        let dir = tempdir_for_test();
        let db_path = dir.join("message_resource.db");
        let conn = Connection::open(&db_path).unwrap();
        conn.execute(
            "CREATE TABLE ChatName2Id (user_name TEXT)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO ChatName2Id (rowid, user_name) VALUES (1, 'room@chatroom')",
            [],
        )
        .unwrap();
        conn.execute(
            "CREATE TABLE MessageResourceInfo (
                chat_id INTEGER,
                message_local_id INTEGER,
                message_local_type INTEGER,
                message_create_time INTEGER,
                packed_info BLOB
            )",
            [],
        )
        .unwrap();

        let old_blob = {
            let mut blob = vec![0x12, 0x22, 0x0A, 0x20];
            blob.extend_from_slice(b"11111111111111111111111111111111");
            blob
        };
        let new_blob = {
            let mut blob = vec![0x12, 0x22, 0x0A, 0x20];
            blob.extend_from_slice(b"22222222222222222222222222222222");
            blob
        };

        conn.execute(
            "INSERT INTO MessageResourceInfo
             (chat_id, message_local_id, message_local_type, message_create_time, packed_info)
             VALUES (?1, ?2, ?3, ?4, ?5)",
            rusqlite::params![1i64, 7i64, 3i64, 1000i64, old_blob],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO MessageResourceInfo
             (chat_id, message_local_id, message_local_type, message_create_time, packed_info)
             VALUES (?1, ?2, ?3, ?4, ?5)",
            rusqlite::params![1i64, 7i64, 3i64, 2000i64, new_blob],
        )
        .unwrap();

        let old = lookup_md5_blocking(&db_path, "room@chatroom", 7, 1000, 3)
            .unwrap()
            .unwrap();
        let new = lookup_md5_blocking(&db_path, "room@chatroom", 7, 2000, 3)
            .unwrap()
            .unwrap();
        assert_eq!(old.md5, "11111111111111111111111111111111");
        assert_eq!(new.md5, "22222222222222222222222222222222");
    }

    #[test]
    fn three_month_candidates_includes_prev_curr_next() {
        // 2025-08-15 (mid-month) → 2025-07, 2025-08, 2025-09
        let ts = chrono::Local
            .with_ymd_and_hms(2025, 8, 15, 12, 0, 0)
            .unwrap()
            .timestamp();
        let v = three_month_candidates(ts);
        assert!(v.contains(&"2025-07".to_string()));
        assert!(v.contains(&"2025-08".to_string()));
        assert!(v.contains(&"2025-09".to_string()));
    }

    #[test]
    fn pick_best_prefers_full_then_h_then_t() {
        let tmp = tempdir_for_test();
        let img = tmp.join("Img");
        std::fs::create_dir_all(&img).unwrap();
        let md5 = "abcd1234";
        std::fs::write(img.join(format!("{}_t.dat", md5)), b"thumb").unwrap();
        std::fs::write(img.join(format!("{}_h.dat", md5)), b"hd").unwrap();
        // 只有 _t / _h 时取 _h
        assert_eq!(
            pick_best_in_img_dir(&img, md5).unwrap().file_name().unwrap(),
            format!("{}_h.dat", md5).as_str()
        );
        // 加 full 后取 full
        std::fs::write(img.join(format!("{}.dat", md5)), b"full").unwrap();
        assert_eq!(
            pick_best_in_img_dir(&img, md5).unwrap().file_name().unwrap(),
            format!("{}.dat", md5).as_str()
        );
    }

    #[test]
    fn three_month_candidates_uses_calendar_months() {
        // 3 月 1 日减 31 天会落到 1 月；必须是 2 月
        let ts = chrono::Local
            .with_ymd_and_hms(2025, 3, 1, 12, 0, 0)
            .unwrap()
            .timestamp();
        assert_eq!(three_month_candidates(ts), vec!["2025-02", "2025-03", "2025-04"]);
        // 1 月 31 日 + 31 天会跳过 2 月；跨年也要对
        let ts = chrono::Local
            .with_ymd_and_hms(2025, 1, 31, 12, 0, 0)
            .unwrap()
            .timestamp();
        assert_eq!(three_month_candidates(ts), vec!["2024-12", "2025-01", "2025-02"]);
        let ts = chrono::Local
            .with_ymd_and_hms(2024, 12, 15, 12, 0, 0)
            .unwrap()
            .timestamp();
        assert_eq!(three_month_candidates(ts), vec!["2024-11", "2024-12", "2025-01"]);
    }

    #[test]
    fn file_name_variants() {
        assert!(is_file_name_variant("a.pdf", "a.pdf"));
        assert!(is_file_name_variant("a(1).pdf", "a.pdf"));
        assert!(is_file_name_variant("a(12).pdf", "a.pdf"));
        assert!(!is_file_name_variant("a().pdf", "a.pdf"));
        assert!(!is_file_name_variant("a(x).pdf", "a.pdf"));
        assert!(!is_file_name_variant("a (1).pdf", "a.pdf"));
        assert!(!is_file_name_variant("a(1).pdf.pdf", "a.pdf"));
        assert!(!is_file_name_variant("ab.pdf", "a.pdf"));
        assert!(!is_file_name_variant("a.pdf(1)", "a.pdf"));
        // 名字本身带括号
        assert!(is_file_name_variant("report (final).pdf", "report (final).pdf"));
        assert!(is_file_name_variant("report (final)(2).pdf", "report (final).pdf"));
        assert!(!is_file_name_variant("report (2).pdf", "report (final).pdf"));
        assert!(is_file_name_variant("v(3)(1).txt", "v(3).txt"));
        assert!(!is_file_name_variant("v(1).txt", "v(3).txt"));
        // 没有扩展名 / 点开头 / 多段扩展名
        assert!(is_file_name_variant("README(1)", "README"));
        assert!(!is_file_name_variant("README(1).md", "README"));
        assert!(is_file_name_variant(".env(1)", ".env"));
        assert!(is_file_name_variant("a.tar(1).gz", "a.tar.gz"));
        assert!(!is_file_name_variant("a(1).tar.gz", "a.tar.gz"));
        // 中文名
        assert!(is_file_name_variant("报告(1).docx", "报告.docx"));
        assert!(!is_file_name_variant("x", ""));
    }

    fn md5_of(bytes: &[u8]) -> String {
        format!("{:x}", md5::compute(bytes))
    }

    /// 2025-08 当月 + 07 / 09 两个邻月目录
    fn file_tree() -> (PathBuf, i64) {
        let root = tempdir_for_test().join("msg").join("file");
        for ym in ["2025-07", "2025-08", "2025-09", "2025-11"] {
            std::fs::create_dir_all(root.join(ym)).unwrap();
        }
        let ts = chrono::Local
            .with_ymd_and_hms(2025, 8, 15, 12, 0, 0)
            .unwrap()
            .timestamp();
        (root, ts)
    }

    #[test]
    fn list_candidates_own_month_first_and_skips_far_months() {
        let (root, ts) = file_tree();
        std::fs::write(root.join("2025-07").join("a.pdf"), b"old").unwrap();
        std::fs::write(root.join("2025-08").join("a(1).pdf"), b"one").unwrap();
        std::fs::write(root.join("2025-08").join("a.pdf"), b"zero").unwrap();
        std::fs::write(root.join("2025-08").join("b.pdf"), b"other").unwrap();
        std::fs::write(root.join("2025-11").join("a.pdf"), b"far").unwrap();
        let names: Vec<String> = list_file_candidates(&root, "a.pdf", ts)
            .iter()
            .map(|p| {
                let month = p.parent().unwrap().file_name().unwrap().to_str().unwrap();
                format!("{}/{}", month, p.file_name().unwrap().to_str().unwrap())
            })
            .collect();
        assert_eq!(names, vec!["2025-08/a(1).pdf", "2025-08/a.pdf", "2025-07/a.pdf"]);
    }

    #[test]
    fn select_by_md5_picks_the_variant_with_matching_content() {
        let (root, ts) = file_tree();
        // 同名同大小、内容不同：只有 md5 能分清
        std::fs::write(root.join("2025-08").join("a.pdf"), b"AAAA").unwrap();
        std::fs::write(root.join("2025-08").join("a(1).pdf"), b"BBBB").unwrap();
        std::fs::write(root.join("2025-09").join("a(2).pdf"), b"CCCCCC").unwrap();
        let c = list_file_candidates(&root, "a.pdf", ts);
        let got = select_file_body(&c, Some(4), Some(&md5_of(b"BBBB")), "a.pdf").unwrap();
        assert_eq!(got.path.file_name().unwrap(), "a(1).pdf");
        assert_eq!(got.matched_by, FileMatchedBy::Md5);
        assert_eq!(got.md5.as_deref(), Some(md5_of(b"BBBB").as_str()));
        // md5 大写也认；大小与 totallen 不符的候选在最后也会被算
        let upper = md5_of(b"CCCCCC").to_ascii_uppercase();
        let got = select_file_body(&c, Some(4), Some(&upper), "a.pdf").unwrap();
        assert_eq!(got.path.file_name().unwrap(), "a(2).pdf");
        // md5 谁都对不上
        let err = select_file_body(&c, Some(4), Some(&md5_of(b"zzz")), "a.pdf").unwrap_err();
        assert!(err.to_string().contains("not downloaded"), "{}", err);
    }

    #[test]
    fn select_by_size_without_md5() {
        let (root, ts) = file_tree();
        std::fs::write(root.join("2025-08").join("a.pdf"), b"AAAA").unwrap();
        std::fs::write(root.join("2025-08").join("a(1).pdf"), b"BBBBBB").unwrap();
        let c = list_file_candidates(&root, "a.pdf", ts);
        let got = select_file_body(&c, Some(6), None, "a.pdf").unwrap();
        assert_eq!(got.path.file_name().unwrap(), "a(1).pdf");
        assert_eq!(got.matched_by, FileMatchedBy::Size);
        // 没有大小相同的
        let err = select_file_body(&c, Some(5), None, "a.pdf").unwrap_err();
        assert!(err.to_string().contains("not downloaded"), "{}", err);
        // 既没有 md5 也没有 totallen
        let err = select_file_body(&c, None, None, "a.pdf").unwrap_err();
        assert!(err.to_string().contains("ambiguous"), "{}", err);
    }

    #[test]
    fn select_by_size_several_candidates_must_be_identical() {
        let (root, ts) = file_tree();
        std::fs::write(root.join("2025-08").join("a.pdf"), b"SAME").unwrap();
        std::fs::write(root.join("2025-07").join("a.pdf"), b"SAME").unwrap();
        let c = list_file_candidates(&root, "a.pdf", ts);
        let got = select_file_body(&c, Some(4), None, "a.pdf").unwrap();
        assert_eq!(got.matched_by, FileMatchedBy::Size);
        assert_eq!(got.path.parent().unwrap().file_name().unwrap(), "2025-08");
        // 同大小、内容不同 → ambiguous
        std::fs::write(root.join("2025-09").join("a(1).pdf"), b"DIFF").unwrap();
        let c = list_file_candidates(&root, "a.pdf", ts);
        let err = select_file_body(&c, Some(4), None, "a.pdf").unwrap_err();
        assert!(err.to_string().contains("ambiguous"), "{}", err);
    }

    #[test]
    fn select_with_no_candidates_is_not_downloaded() {
        let (root, ts) = file_tree();
        let c = list_file_candidates(&root, "missing.zip", ts);
        assert!(c.is_empty());
        let err = select_file_body(&c, Some(1), Some(&md5_of(b"x")), "missing.zip").unwrap_err();
        assert!(err.to_string().contains("not downloaded"), "{}", err);
        // 根目录都不存在
        let c = list_file_candidates(&root.join("nope"), "missing.zip", ts);
        assert!(c.is_empty());
    }

    fn tempdir_for_test() -> PathBuf {
        let pid = std::process::id();
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let p = std::env::temp_dir().join(format!("wx-cli-attach-test-{}-{}", pid, nanos));
        std::fs::create_dir_all(&p).unwrap();
        p
    }
}
