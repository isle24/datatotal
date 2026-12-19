pub mod ai;
mod ai_storage;
pub mod metrics;
pub mod monitor;
pub mod nas;
pub mod navigation;
pub mod storage;

pub type Result<T> = std::result::Result<T, String>;

fn unix_seconds() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}

#[cfg(test)]
mod tests;
