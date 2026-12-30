//! The unified engine: atomic record writes, hybrid search, agent state.

use std::collections::{BTreeMap, HashMap};
use std::fmt;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use roaring::RoaringBitmap;
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::{bm25, fusion, store, vector};

pub fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

#[derive(Debug)]
pub enum EngineError {
    Sqlite(rusqlite::Error),
    Json(serde_json::Error),
    Message(String),
}

impl fmt::Display for EngineError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            EngineError::Sqlite(e) => write!(f, "sqlite: {e}"),
            EngineError::Json(e) => write!(f, "json: {e}"),
            EngineError::Message(m) => write!(f, "{m}"),
        }
    }
}

impl std::error::Error for EngineError {}

impl From<rusqlite::Error> for EngineError {
    fn from(e: rusqlite::Error) -> Self {
        EngineError::Sqlite(e)
    }
}

impl From<serde_json::Error> for EngineError {
    fn from(e: serde_json::Error) -> Self {
        EngineError::Json(e)
    }
}

pub type Result<T> = std::result::Result<T, EngineError>;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Record {
    pub id: i64,
    pub external_id: String,
    pub tenant: String,
    pub session: Option<String>,
    pub kind: String,
    pub content: String,
    pub created_at: f64,
    pub expires_at: Option<f64>,
    pub has_vector: bool,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct AddMemory {
    #[serde(default)]
    pub memory_id: Option<String>,
    #[serde(default)]
    pub tenant: Option<String>,
    #[serde(default)]
    pub session: Option<String>,
    #[serde(default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub content: String,
    #[serde(default)]
    pub ttl_seconds: Option<i64>,
    #[serde(default)]
    pub created_at: Option<f64>,
    #[serde(default)]
    pub vector: Option<Vec<f32>>,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct SearchRequest {
    #[serde(default)]
    pub query: Option<String>,
    #[serde(default)]
    pub vector: Option<Vec<f32>>,
    #[serde(default)]
    pub tenant: Option<String>,
    #[serde(default)]
    pub session: Option<String>,
    #[serde(default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub limit: Option<usize>,
    #[serde(default)]
    pub budget_tokens: Option<usize>,
    /// "hybrid" (default), "lexical", "vector" or "recent".
    #[serde(default)]
    pub mode: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct SearchResult {
    pub id: i64,
    pub external_id: String,
    pub tenant: String,
    pub session: Option<String>,
    pub kind: String,
    pub content: String,
    pub created_at: f64,
    pub score: f64,
    pub bm25_score: Option<f64>,
    pub vector_score: Option<f32>,
    pub bm25_rank: Option<usize>,
    pub vector_rank: Option<usize>,
}

#[derive(Debug, Clone, Serialize)]
pub struct SearchResponse {
    pub mode: String,
    pub results: Vec<SearchResult>,
    pub lexical_candidates: usize,
    pub vector_candidates: usize,
    pub took_ms: f64,
}

#[derive(Debug, Clone, Serialize)]
pub struct StateEntry {
    pub tenant: String,
    pub session: String,
    pub key: String,
    pub value: Value,
    pub updated_at: f64,
    pub expires_at: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Default)]
pub struct ImportReport {
    pub legacy_path: String,
    pub atoms_total: usize,
    pub atoms_imported: usize,
    pub atoms_skipped: usize,
    pub turns_total: usize,
    pub turns_imported: usize,
    pub turns_skipped: usize,
    pub kv_total: usize,
    pub kv_imported: usize,
    pub kv_skipped: usize,
    pub vectors_imported: usize,
    pub verified: bool,
    pub archived_to: Option<String>,
}

pub struct Engine {
    conn: Connection,
    path: String,
    max_ram_mb: u32,
}

fn prune_tx(tx: &Transaction<'_>, now: f64) -> rusqlite::Result<usize> {
    let ids: Vec<i64> = {
        let mut stmt =
            tx.prepare("SELECT id FROM records WHERE expires_at IS NOT NULL AND expires_at <= ?1")?;
        let rows = stmt.query_map([now], |r| r.get::<_, i64>(0))?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    for id in &ids {
        tx.execute("DELETE FROM postings WHERE record_id = ?1", [id])?;
        tx.execute("DELETE FROM doc_stats WHERE record_id = ?1", [id])?;
        tx.execute("DELETE FROM records WHERE id = ?1", [id])?;
    }
    tx.execute(
        "DELETE FROM kv WHERE expires_at IS NOT NULL AND expires_at <= ?1",
        [now],
    )?;
    Ok(ids.len())
}

fn escape_like(text: &str) -> String {
    text.replace('\\', "\\\\")
        .replace('%', "\\%")
        .replace('_', "\\_")
}

fn map_record(row: &rusqlite::Row<'_>) -> rusqlite::Result<Record> {
    Ok(Record {
        id: row.get(0)?,
        external_id: row.get(1)?,
        tenant: row.get(2)?,
        session: row.get(3)?,
        kind: row.get(4)?,
        content: row.get(5)?,
        created_at: row.get(6)?,
        expires_at: row.get(7)?,
        has_vector: row.get(8)?,
    })
}

const RECORD_COLUMNS: &str =
    "id, external_id, tenant, session, kind, content, created_at, expires_at, vector IS NOT NULL";

impl Engine {
    pub fn open(path: &str, max_ram_mb: u32) -> Result<Self> {
        let conn = store::open(path, max_ram_mb)?;
        crate::events::ensure_schema(&conn)?;
        let mut engine = Engine {
            conn,
            path: path.to_string(),
            max_ram_mb,
        };
        engine.prune_expired()?;
        Ok(engine)
    }

    pub fn in_memory() -> Result<Self> {
        Engine::open(":memory:", 64)
    }

    pub fn path(&self) -> &str {
        &self.path
    }

    pub fn max_ram_mb(&self) -> u32 {
        self.max_ram_mb
    }

    pub fn prune_expired(&mut self) -> Result<usize> {
        let now = now();
        let any: bool = self.conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM records WHERE expires_at IS NOT NULL AND expires_at <= ?1)
                 OR EXISTS(SELECT 1 FROM kv WHERE expires_at IS NOT NULL AND expires_at <= ?1)",
            [now],
            |r| r.get(0),
        )?;
        if !any {
            return Ok(0);
        }
        let tx = self.conn.transaction()?;
        let n = prune_tx(&tx, now)?;
        tx.commit()?;
        Ok(n)
    }

    pub fn get_record(&self, id: i64) -> Result<Option<Record>> {
        let sql = format!("SELECT {RECORD_COLUMNS} FROM records WHERE id = ?1");
        self.conn
            .query_row(&sql, [id], map_record)
            .optional()
            .map_err(Into::into)
    }

    pub fn get_record_by_external_id(&self, external_id: &str) -> Result<Option<Record>> {
        let sql = format!("SELECT {RECORD_COLUMNS} FROM records WHERE external_id = ?1");
        self.conn
            .query_row(&sql, [external_id], map_record)
            .optional()
            .map_err(Into::into)
    }

    /// Store a memory. One transaction writes the record, its BM25 postings and
    /// its SQ8 vector, so no index can hold a ghost entry.
    pub fn add_memory(&mut self, req: AddMemory) -> Result<Record> {
        if req.content.trim().is_empty() {
            return Err(EngineError::Message("content is empty".into()));
        }
        let tenant = req
            .tenant
            .clone()
            .filter(|t| !t.is_empty())
            .unwrap_or_else(|| "default".to_string());
        let session = req.session.clone().filter(|s| !s.is_empty());
        let kind = req
            .kind
            .clone()
            .filter(|k| !k.is_empty())
            .unwrap_or_else(|| "memory".to_string())
            .to_lowercase();
        let memory_id = req.memory_id.clone().filter(|m| !m.is_empty());
        let now = now();
        let created_at = req.created_at.unwrap_or(now);
        let expires_at = req.ttl_seconds.map(|t| now + t as f64);

        let (qvec, qscale, qdim): (Option<Vec<u8>>, Option<f64>, Option<i64>) = match &req.vector {
            Some(v) if !v.is_empty() => {
                let normalised = vector::normalize(v);
                let (q, scale) = vector::quantize(&normalised);
                let bytes: Vec<u8> = q.into_iter().map(|x| x as u8).collect();
                (
                    Some(bytes),
                    Some(scale as f64),
                    Some(normalised.len() as i64),
                )
            }
            _ => (None, None, None),
        };

        let tf_map = bm25::term_frequencies(&req.content);
        let doc_len = tf_map.values().sum::<i64>();

        let tx = self.conn.transaction()?;
        prune_tx(&tx, now)?;

        let existing: Option<i64> = match &memory_id {
            Some(mid) => tx
                .query_row(
                    "SELECT id FROM records WHERE external_id = ?1",
                    [mid],
                    |r| r.get(0),
                )
                .optional()?,
            None => None,
        };

        let id = match existing {
            Some(id) => {
                tx.execute(
                    "UPDATE records SET tenant = ?1, session = ?2, kind = ?3, content = ?4,
                     expires_at = ?5, vector = ?6, vector_scale = ?7, vector_dim = ?8 WHERE id = ?9",
                    params![
                        tenant,
                        session,
                        kind,
                        req.content,
                        expires_at,
                        qvec,
                        qscale,
                        qdim,
                        id
                    ],
                )?;
                id
            }
            None => {
                tx.execute(
                    "INSERT INTO records (external_id, tenant, session, kind, content, created_at,
                     expires_at, vector, vector_scale, vector_dim)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
                    params![
                        memory_id,
                        tenant,
                        session,
                        kind,
                        req.content,
                        created_at,
                        expires_at,
                        qvec,
                        qscale,
                        qdim
                    ],
                )?;
                let id = tx.last_insert_rowid();
                if memory_id.is_none() {
                    let generated = format!("m-{id:016x}");
                    tx.execute(
                        "UPDATE records SET external_id = ?1 WHERE id = ?2",
                        params![generated, id],
                    )?;
                }
                id
            }
        };

        tx.execute("DELETE FROM postings WHERE record_id = ?1", [id])?;
        tx.execute("DELETE FROM doc_stats WHERE record_id = ?1", [id])?;
        for (term, tf) in &tf_map {
            tx.execute(
                "INSERT INTO postings (term, record_id, tf) VALUES (?1, ?2, ?3)",
                params![term, id, tf],
            )?;
        }
        tx.execute(
            "INSERT INTO doc_stats (record_id, doc_len) VALUES (?1, ?2)",
            params![id, doc_len],
        )?;
        // The same transaction appends the event, so a committed memory
        // always has its log row and a rolled-back one has neither.
        crate::events::append_tx(
            &tx,
            &crate::events::NewEvent {
                ts: created_at,
                user: tenant.clone(),
                session: session.clone(),
                kind: "remember".into(),
                text: req.content.clone(),
                predicate: None,
                value: None,
            },
        )?;
        tx.commit()?;

        self.get_record(id)?
            .ok_or_else(|| EngineError::Message("record vanished after write".into()))
    }

    fn prefilter(
        &self,
        tenant: &str,
        session: Option<&str>,
        kind: Option<&str>,
    ) -> Result<RoaringBitmap> {
        let now = now();
        let mut bitmap = RoaringBitmap::new();
        let mut stmt = self.conn.prepare(
            "SELECT id FROM records
             WHERE tenant = ?1
               AND (?2 IS NULL OR session = ?2)
               AND (?3 IS NULL OR kind = ?3)
               AND (expires_at IS NULL OR expires_at > ?4)",
        )?;
        let rows = stmt.query_map(params![tenant, session, kind, now], |r| r.get::<_, i64>(0))?;
        for id in rows {
            bitmap.insert(id? as u32);
        }
        Ok(bitmap)
    }

    fn lexical_ranking(
        &self,
        query: &str,
        bitmap: &RoaringBitmap,
        candidate_k: usize,
    ) -> Result<Vec<(i64, f64)>> {
        let n_docs: f64 = self
            .conn
            .query_row("SELECT COUNT(*) FROM doc_stats", [], |r| r.get::<_, i64>(0))?
            as f64;
        if n_docs == 0.0 {
            return Ok(Vec::new());
        }
        let sum_len: f64 =
            self.conn
                .query_row("SELECT COALESCE(SUM(doc_len), 0) FROM doc_stats", [], |r| {
                    r.get::<_, i64>(0)
                })? as f64;
        let avg_len = (sum_len / n_docs).max(1.0);

        let mut terms = bm25::tokenize(query);
        terms.sort();
        terms.dedup();

        let mut scores: BTreeMap<i64, f64> = BTreeMap::new();
        for term in terms {
            let df: f64 = self.conn.query_row(
                "SELECT COUNT(*) FROM postings WHERE term = ?1",
                [&term],
                |r| r.get::<_, i64>(0),
            )? as f64;
            if df == 0.0 {
                continue;
            }
            let idf = bm25::idf(n_docs, df);
            let mut stmt = self.conn.prepare(
                "SELECT p.record_id, p.tf, d.doc_len
                 FROM postings p JOIN doc_stats d ON d.record_id = p.record_id
                 WHERE p.term = ?1",
            )?;
            let rows = stmt.query_map([&term], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, i64>(2)?,
                ))
            })?;
            for row in rows {
                let (rid, tf, dl) = row?;
                if !bitmap.contains(rid as u32) {
                    continue;
                }
                let s = bm25::contribution(tf as f64, dl as f64, avg_len, idf);
                *scores.entry(rid).or_insert(0.0) += s;
            }
        }
        let mut scored: Vec<(i64, f64)> = scores.into_iter().collect();
        scored.sort_by(|a, b| {
            b.1.partial_cmp(&a.1)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(a.0.cmp(&b.0))
        });
        scored.truncate(candidate_k);
        Ok(scored)
    }

    fn vector_ranking(
        &self,
        query_vector: &[f32],
        bitmap: &RoaringBitmap,
        candidate_k: usize,
    ) -> Result<Vec<(i64, f32)>> {
        let normalised = vector::normalize(query_vector);
        let (qq, qs) = vector::quantize(&normalised);
        let mut stmt = self.conn.prepare(
            "SELECT id, vector, vector_scale, vector_dim FROM records WHERE vector IS NOT NULL",
        )?;
        let rows = stmt.query_map([], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, Vec<u8>>(1)?,
                r.get::<_, f64>(2)?,
                r.get::<_, i64>(3)?,
            ))
        })?;
        let mut scored: Vec<(i64, f32)> = Vec::new();
        for row in rows {
            let (id, blob, scale, dim) = row?;
            if !bitmap.contains(id as u32) {
                continue;
            }
            if dim as usize != qq.len() || blob.len() != qq.len() {
                continue;
            }
            let stored: Vec<i8> = blob.iter().map(|b| *b as i8).collect();
            if let Some(d) = vector::approx_dot(&qq, qs, &stored, scale as f32) {
                scored.push((id, d));
            }
        }
        scored.sort_by(|a, b| {
            b.1.partial_cmp(&a.1)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(a.0.cmp(&b.0))
        });
        scored.truncate(candidate_k);
        Ok(scored)
    }

    pub fn search(&mut self, req: SearchRequest) -> Result<SearchResponse> {
        let started = Instant::now();
        self.prune_expired()?;
        let now = now();
        let tenant = req
            .tenant
            .clone()
            .filter(|t| !t.is_empty())
            .unwrap_or_else(|| "default".to_string());
        let session = req.session.clone().filter(|s| !s.is_empty());
        let kind = req.kind.clone().filter(|k| !k.is_empty());
        let limit = req.limit.unwrap_or(5).clamp(1, 1000);
        let mode = req
            .mode
            .clone()
            .unwrap_or_else(|| "hybrid".to_string())
            .to_lowercase();

        let bitmap = self.prefilter(&tenant, session.as_deref(), kind.as_deref())?;
        let query = req.query.clone().unwrap_or_default();
        let has_query = !query.trim().is_empty();
        let has_vector = req.vector.as_ref().map(|v| !v.is_empty()).unwrap_or(false);
        let want_lexical = has_query && mode != "vector" && mode != "recent";
        let want_vector = has_vector && mode != "lexical" && mode != "recent";
        let candidate_k = (limit * 8).max(64);

        let lexical = if want_lexical {
            self.lexical_ranking(&query, &bitmap, candidate_k)?
        } else {
            Vec::new()
        };
        let vectors = if want_vector {
            self.vector_ranking(req.vector.as_deref().unwrap_or(&[]), &bitmap, candidate_k)?
        } else {
            Vec::new()
        };
        let lexical_candidates = lexical.len();
        let vector_candidates = vectors.len();

        let lex_scores: HashMap<i64, f64> = lexical.iter().copied().collect();
        let lex_ranks: HashMap<i64, usize> = lexical
            .iter()
            .enumerate()
            .map(|(i, (id, _))| (*id, i + 1))
            .collect();
        let vec_scores: HashMap<i64, f32> = vectors.iter().copied().collect();
        let vec_ranks: HashMap<i64, usize> = vectors
            .iter()
            .enumerate()
            .map(|(i, (id, _))| (*id, i + 1))
            .collect();

        let lex_ids: Vec<i64> = lexical.iter().map(|(id, _)| *id).collect();
        let vec_ids: Vec<i64> = vectors.iter().map(|(id, _)| *id).collect();

        let mut ranked: Vec<(i64, f64)> = Vec::new();
        let effective_mode;
        if !lex_ids.is_empty() && !vec_ids.is_empty() {
            effective_mode = "hybrid".to_string();
            let fused = fusion::rrf(&[(&lex_ids, 1.0), (&vec_ids, 1.0)]);
            ranked = fused.into_iter().collect();
            ranked.sort_by(|a, b| {
                b.1.partial_cmp(&a.1)
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .then(a.0.cmp(&b.0))
            });
        } else if !lex_ids.is_empty() {
            effective_mode = "lexical".to_string();
            let fused = fusion::rrf(&[(&lex_ids, 1.0)]);
            let mut list: Vec<(i64, f64)> = fused.into_iter().collect();
            list.sort_by(|a, b| {
                b.1.partial_cmp(&a.1)
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .then(a.0.cmp(&b.0))
            });
            ranked = list;
        } else if !vec_ids.is_empty() {
            effective_mode = "vector".to_string();
            let fused = fusion::rrf(&[(&vec_ids, 1.0)]);
            let mut list: Vec<(i64, f64)> = fused.into_iter().collect();
            list.sort_by(|a, b| {
                b.1.partial_cmp(&a.1)
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .then(a.0.cmp(&b.0))
            });
            ranked = list;
        } else if want_lexical || want_vector {
            // A query was given and nothing matched within the filter. Return
            // an empty result set instead of falling back to browsing.
            effective_mode = if want_lexical && want_vector {
                "hybrid".to_string()
            } else if want_lexical {
                "lexical".to_string()
            } else {
                "vector".to_string()
            };
        } else {
            effective_mode = "recent".to_string();
            let mut stmt = self.conn.prepare(
                "SELECT id FROM records WHERE tenant = ?1
                   AND (?2 IS NULL OR session = ?2)
                   AND (?3 IS NULL OR kind = ?3)
                   AND (expires_at IS NULL OR expires_at > ?4)
                 ORDER BY created_at DESC, id DESC",
            )?;
            let rows =
                stmt.query_map(params![tenant, session, kind, now], |r| r.get::<_, i64>(0))?;
            for id in rows {
                let id = id?;
                if bitmap.contains(id as u32) {
                    ranked.push((id, 0.0));
                }
            }
        }

        let mut results = Vec::new();
        let mut used_tokens = 0usize;
        for (id, score) in ranked {
            if results.len() >= limit {
                break;
            }
            let record = match self.get_record(id)? {
                Some(r) => r,
                None => continue,
            };
            if let Some(budget) = req.budget_tokens {
                let t = fusion::estimate_tokens(&record.content);
                if !results.is_empty() && used_tokens + t > budget {
                    continue;
                }
                used_tokens += t;
            }
            results.push(SearchResult {
                id: record.id,
                external_id: record.external_id,
                tenant: record.tenant,
                session: record.session,
                kind: record.kind,
                content: record.content,
                created_at: record.created_at,
                score,
                bm25_score: lex_scores.get(&id).copied(),
                vector_score: vec_scores.get(&id).copied(),
                bm25_rank: lex_ranks.get(&id).copied(),
                vector_rank: vec_ranks.get(&id).copied(),
            });
        }

        Ok(SearchResponse {
            mode: effective_mode,
            results,
            lexical_candidates,
            vector_candidates,
            took_ms: started.elapsed().as_secs_f64() * 1000.0,
        })
    }

    /// Remove one memory by external id or numeric id.
    pub fn delete_memory(&mut self, id_or_external: &str, tenant: Option<&str>) -> Result<bool> {
        let id: Option<i64> = match tenant {
            Some(t) => self
                .conn
                .query_row(
                    "SELECT id FROM records WHERE (external_id = ?1 OR id = ?2) AND tenant = ?3",
                    params![id_or_external, id_or_external.parse::<i64>().ok(), t],
                    |r| r.get(0),
                )
                .optional()?,
            None => self
                .conn
                .query_row(
                    "SELECT id FROM records WHERE external_id = ?1 OR id = ?2",
                    params![id_or_external, id_or_external.parse::<i64>().ok()],
                    |r| r.get(0),
                )
                .optional()?,
        };
        let id = match id {
            Some(id) => id,
            None => return Ok(false),
        };
        let tx = self.conn.transaction()?;
        tx.execute("DELETE FROM postings WHERE record_id = ?1", [id])?;
        tx.execute("DELETE FROM doc_stats WHERE record_id = ?1", [id])?;
        let removed = tx.execute("DELETE FROM records WHERE id = ?1", [id])?;
        tx.commit()?;
        Ok(removed > 0)
    }

    pub fn delete_tenant(&mut self, tenant: &str) -> Result<Value> {
        let tx = self.conn.transaction()?;
        let ids: Vec<i64> = {
            let mut stmt = tx.prepare("SELECT id FROM records WHERE tenant = ?1")?;
            let rows = stmt.query_map([tenant], |r| r.get::<_, i64>(0))?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        for id in &ids {
            tx.execute("DELETE FROM postings WHERE record_id = ?1", [id])?;
            tx.execute("DELETE FROM doc_stats WHERE record_id = ?1", [id])?;
        }
        let records = tx.execute("DELETE FROM records WHERE tenant = ?1", [tenant])?;
        let state = tx.execute("DELETE FROM kv WHERE tenant = ?1", [tenant])?;
        tx.commit()?;
        Ok(json!({"tenant": tenant, "records_deleted": records, "state_deleted": state}))
    }

    pub fn set_state(
        &mut self,
        tenant: &str,
        session: &str,
        key: &str,
        value: &Value,
        ttl_seconds: Option<i64>,
    ) -> Result<StateEntry> {
        if key.is_empty() {
            return Err(EngineError::Message("state key is empty".into()));
        }
        let tenant = if tenant.is_empty() { "default" } else { tenant };
        let session = if session.is_empty() {
            "default"
        } else {
            session
        };
        let now = now();
        let expires_at = ttl_seconds.map(|t| now + t as f64);
        let text = serde_json::to_string(value)?;
        let tx = self.conn.transaction()?;
        tx.execute(
            "INSERT INTO kv (tenant, session, key, value, updated_at, expires_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)
             ON CONFLICT(tenant, session, key) DO UPDATE SET
               value = excluded.value,
               updated_at = excluded.updated_at,
               expires_at = excluded.expires_at",
            params![tenant, session, key, text, now, expires_at],
        )?;
        tx.commit()?;
        Ok(StateEntry {
            tenant: tenant.to_string(),
            session: session.to_string(),
            key: key.to_string(),
            value: value.clone(),
            updated_at: now,
            expires_at,
        })
    }

    pub fn get_state(&self, tenant: &str, session: &str, key: &str) -> Result<Option<StateEntry>> {
        let tenant = if tenant.is_empty() { "default" } else { tenant };
        let session = if session.is_empty() {
            "default"
        } else {
            session
        };
        let row = self
            .conn
            .query_row(
                "SELECT value, updated_at, expires_at FROM kv
                 WHERE tenant = ?1 AND session = ?2 AND key = ?3",
                params![tenant, session, key],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, f64>(1)?,
                        r.get::<_, Option<f64>>(2)?,
                    ))
                },
            )
            .optional()?;
        let (text, updated_at, expires_at) = match row {
            Some(r) => r,
            None => return Ok(None),
        };
        if let Some(exp) = expires_at {
            if exp <= now() {
                return Ok(None);
            }
        }
        let value: Value = serde_json::from_str(&text)?;
        Ok(Some(StateEntry {
            tenant: tenant.to_string(),
            session: session.to_string(),
            key: key.to_string(),
            value,
            updated_at,
            expires_at,
        }))
    }

    pub fn delete_state(&mut self, tenant: &str, session: &str, key: &str) -> Result<bool> {
        let tenant = if tenant.is_empty() { "default" } else { tenant };
        let session = if session.is_empty() {
            "default"
        } else {
            session
        };
        let removed = self.conn.execute(
            "DELETE FROM kv WHERE tenant = ?1 AND session = ?2 AND key = ?3",
            params![tenant, session, key],
        )?;
        Ok(removed > 0)
    }

    /// Live state entries for one tenant, optionally narrowed to a session
    /// prefix (segment boundary, so `/a/b` does not match `/a/bc`) and a key
    /// prefix. Used by the LangGraph catalog, which keeps its items in `kv`.
    pub fn list_state(
        &self,
        tenant: &str,
        session_prefix: Option<&str>,
        key_prefix: Option<&str>,
    ) -> Result<Value> {
        let tenant = if tenant.is_empty() { "default" } else { tenant };
        let now = now();
        let like = session_prefix.map(|p| {
            if p.ends_with('/') {
                format!("{}%", escape_like(p))
            } else {
                format!("{}/%", escape_like(p))
            }
        });
        let mut stmt = self.conn.prepare(
            "SELECT tenant, session, key, value, updated_at, expires_at FROM kv
             WHERE tenant = ?1 AND (expires_at IS NULL OR expires_at > ?2)
               AND (?3 IS NULL OR session = ?3 OR session LIKE ?4 ESCAPE '\\')
             ORDER BY session, key",
        )?;
        let rows = stmt.query_map(params![tenant, now, session_prefix, like], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, f64>(4)?,
                r.get::<_, Option<f64>>(5)?,
            ))
        })?;
        let mut entries = Vec::new();
        for row in rows {
            let (tenant, session, key, text, updated_at, expires_at) = row?;
            if let Some(prefix) = key_prefix {
                if !key.starts_with(prefix) {
                    continue;
                }
            }
            let value: Value = serde_json::from_str(&text)?;
            entries.push(json!({
                "tenant": tenant,
                "session": session,
                "key": key,
                "value": value,
                "updated_at": updated_at,
                "expires_at": expires_at
            }));
        }
        Ok(json!({"entries": entries}))
    }

    pub fn namespaces(&self) -> Result<Value> {
        let now = now();
        let mut tenants = Vec::new();
        let names: Vec<String> = {
            let mut stmt = self.conn.prepare(
                "SELECT tenant FROM records UNION SELECT tenant FROM kv ORDER BY tenant",
            )?;
            let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        for tenant in names {
            let records: i64 = self.conn.query_row(
                "SELECT COUNT(*) FROM records WHERE tenant = ?1",
                [&tenant],
                |r| r.get(0),
            )?;
            let mut sessions = Vec::new();
            let mut sstmt = self.conn.prepare(
                "SELECT COALESCE(session, ''), COUNT(*) FROM records
                 WHERE tenant = ?1 GROUP BY session ORDER BY session",
            )?;
            let srows = sstmt.query_map([&tenant], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
            })?;
            for srow in srows {
                let (session, count) = srow?;
                sessions.push(json!({
                    "session": if session.is_empty() { Value::Null } else { Value::String(session) },
                    "records": count
                }));
            }
            let state: i64 = self.conn.query_row(
                "SELECT COUNT(*) FROM kv WHERE tenant = ?1
                 AND (expires_at IS NULL OR expires_at > ?2)",
                params![tenant, now],
                |r| r.get(0),
            )?;
            tenants.push(json!({
                "tenant": tenant, "records": records, "sessions": sessions, "state_entries": state
            }));
        }
        let state_rows: i64 = self.conn.query_row(
            "SELECT COUNT(*) FROM kv WHERE expires_at IS NULL OR expires_at > ?1",
            [now],
            |r| r.get(0),
        )?;
        Ok(json!({"tenants": tenants, "state_entries": state_rows}))
    }

    pub fn stats(&self) -> Result<Value> {
        let scalar = |sql: &str| -> Result<i64> { Ok(self.conn.query_row(sql, [], |r| r.get(0))?) };
        let schema_version: String = self
            .conn
            .query_row(
                "SELECT value FROM engine_meta WHERE key = 'schema_version'",
                [],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or_else(|| "unknown".to_string());
        Ok(json!({
            "engine": "infinity-engine",
            "engine_version": crate::ENGINE_VERSION,
            "schema_version": schema_version,
            "path": self.path,
            "max_ram_mb": self.max_ram_mb,
            "records": scalar("SELECT COUNT(*) FROM records")?,
            "vectors": scalar("SELECT COUNT(*) FROM records WHERE vector IS NOT NULL")?,
            "postings": scalar("SELECT COUNT(*) FROM postings")?,
            "terms": scalar("SELECT COUNT(DISTINCT term) FROM postings")?,
            "state_entries": scalar("SELECT COUNT(*) FROM kv")?,
        }))
    }

    /// Import an existing InfinityDB Python SQLite store into the unified
    /// engine: L1 atoms become `memory` records, L1 turn windows become `turn`
    /// records (with their L2 vectors quantised to SQ8), and legacy key-value
    /// records become state entries. Nothing is deleted unless the counts
    /// verify and `archive` is true.
    pub fn import_legacy(&mut self, legacy_path: &str, archive: bool) -> Result<ImportReport> {
        if !std::path::Path::new(legacy_path).exists() {
            return Err(EngineError::Message(format!("no such file: {legacy_path}")));
        }
        let legacy = store::open_read_only(legacy_path)?;
        let mut report = ImportReport {
            legacy_path: legacy_path.to_string(),
            ..Default::default()
        };

        if store::table_exists(&legacy, "l1_atoms")? {
            let total: i64 = legacy.query_row("SELECT COUNT(*) FROM l1_atoms", [], |r| r.get(0))?;
            report.atoms_total = total as usize;
            let rows: Vec<(String, String, String, f64)> = {
                let mut stmt =
                    legacy.prepare("SELECT id, user_id, fact, ts FROM l1_atoms ORDER BY ts, id")?;
                let mapped = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, f64>(3)?,
                    ))
                })?;
                mapped.collect::<rusqlite::Result<Vec<_>>>()?
            };
            for (id, user_id, fact, ts) in rows {
                if self.get_record_by_external_id(&id)?.is_some() {
                    report.atoms_skipped += 1;
                    continue;
                }
                self.add_memory(AddMemory {
                    memory_id: Some(id),
                    tenant: Some(user_id),
                    session: None,
                    kind: Some("memory".into()),
                    content: fact,
                    ttl_seconds: None,
                    created_at: Some(ts),
                    vector: None,
                })?;
                report.atoms_imported += 1;
            }
        }

        let has_vectors = store::table_exists(&legacy, "l2_vectors")?;
        if store::table_exists(&legacy, "l1_turn_windows")? {
            let total: i64 =
                legacy.query_row("SELECT COUNT(*) FROM l1_turn_windows", [], |r| r.get(0))?;
            report.turns_total = total as usize;
            let rows: Vec<(String, String, Option<String>, String, f64, i64)> = {
                let mut stmt = legacy.prepare(
                    "SELECT atom_id, user_id, session_id, turn_text, ts, rowid
                     FROM l1_turn_windows ORDER BY ts, rowid",
                )?;
                let mapped = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, Option<String>>(2)?,
                        r.get::<_, String>(3)?,
                        r.get::<_, f64>(4)?,
                        r.get::<_, i64>(5)?,
                    ))
                })?;
                mapped.collect::<rusqlite::Result<Vec<_>>>()?
            };
            for (atom_id, user_id, session_id, turn_text, ts, rowid) in rows {
                if self.get_record_by_external_id(&atom_id)?.is_some() {
                    report.turns_skipped += 1;
                    continue;
                }
                let mut vector: Option<Vec<f32>> = None;
                if has_vectors {
                    let blob: Option<Vec<u8>> = legacy
                        .query_row(
                            "SELECT vec FROM l2_vectors WHERE window_rowid = ?1
                             ORDER BY model LIMIT 1",
                            [rowid],
                            |r| r.get::<_, Vec<u8>>(0),
                        )
                        .optional()?;
                    if let Some(bytes) = blob {
                        if bytes.len() % 4 == 0 && !bytes.is_empty() {
                            let floats: Vec<f32> = bytes
                                .chunks_exact(4)
                                .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
                                .collect();
                            vector = Some(floats);
                        }
                    }
                }
                let had_vector = vector.is_some();
                self.add_memory(AddMemory {
                    memory_id: Some(atom_id),
                    tenant: Some(user_id),
                    session: session_id,
                    kind: Some("turn".into()),
                    content: turn_text,
                    ttl_seconds: None,
                    created_at: Some(ts),
                    vector,
                })?;
                report.turns_imported += 1;
                if had_vector {
                    report.vectors_imported += 1;
                }
            }
        }

        if store::table_exists(&legacy, "legacy_memories")? {
            let total: i64 =
                legacy.query_row("SELECT COUNT(*) FROM legacy_memories", [], |r| r.get(0))?;
            report.kv_total = total as usize;
            let rows: Vec<(String, String, String)> = {
                let mut stmt = legacy
                    .prepare("SELECT memory_key, content, created_at FROM legacy_memories")?;
                let mapped = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                })?;
                mapped.collect::<rusqlite::Result<Vec<_>>>()?
            };
            for (key, content, created_at) in rows {
                if self.get_state("default", "legacy", &key)?.is_some() {
                    report.kv_skipped += 1;
                    continue;
                }
                self.set_state(
                    "default",
                    "legacy",
                    &key,
                    &json!({"content": content, "created_at": created_at}),
                    None,
                )?;
                report.kv_imported += 1;
            }
        }

        report.verified = report.atoms_imported + report.atoms_skipped == report.atoms_total
            && report.turns_imported + report.turns_skipped == report.turns_total
            && report.kv_imported + report.kv_skipped == report.kv_total;
        drop(legacy);

        let has_source_rows = report.atoms_total + report.turns_total + report.kv_total > 0;
        if archive && report.verified && has_source_rows {
            let mut target = format!("{legacy_path}.imported.bak");
            let mut n = 1;
            while std::path::Path::new(&target).exists() {
                target = format!("{legacy_path}.imported.{n}.bak");
                n += 1;
            }
            std::fs::rename(legacy_path, &target)
                .map_err(|e| EngineError::Message(format!("archive failed: {e}")))?;
            for suffix in ["-wal", "-shm"] {
                let sidecar = format!("{legacy_path}{suffix}");
                if std::path::Path::new(&sidecar).exists() {
                    let _ = std::fs::rename(&sidecar, format!("{target}{suffix}"));
                }
            }
            report.archived_to = Some(target);
        }
        Ok(report)
    }
}
