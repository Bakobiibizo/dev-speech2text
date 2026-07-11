use std::net::SocketAddr;
use std::sync::Arc;

use axum::{
    extract::{DefaultBodyLimit, State},
    http::{HeaderMap, StatusCode},
    response::IntoResponse,
    routing::{get, post},
    Json, Router,
};
use reqwest::Client;
use serde::{Deserialize, Serialize};
use tokio::net::TcpListener;
use tokio::sync::RwLock;
use tower_http::cors::CorsLayer;
use tracing::{error, info};

mod backend;
mod config;

#[derive(Clone)]
struct AppState {
    config: Arc<config::Config>,
    client: Client,
    ready: Arc<RwLock<bool>>,
}

#[derive(Deserialize)]
struct SttRequest {
    audio: Option<String>,
    audio_url: Option<String>,
    filename: Option<String>,
    response_format: Option<String>,
    timestamps: Option<bool>,
}

#[derive(Serialize)]
struct ReadyStatus {
    ready: bool,
}

async fn health() -> &'static str {
    "ok"
}

async fn ready(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    let ready = *state.ready.read().await;
    let status = if ready {
        StatusCode::OK
    } else {
        StatusCode::SERVICE_UNAVAILABLE
    };
    (status, Json(ReadyStatus { ready }))
}

async fn warm(State(state): State<Arc<AppState>>) -> impl IntoResponse {
    match call_backend_health(&state).await {
        Ok(_) => {
            *state.ready.write().await = true;
            (StatusCode::OK, "warmed")
        }
        Err(err) => {
            error!("warm failed: {}", err);
            (StatusCode::BAD_GATEWAY, "warm failed")
        }
    }
}

async fn transcribe(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(req): Json<SttRequest>,
) -> impl IntoResponse {
    if !authorized(&state, &headers) {
        return (StatusCode::UNAUTHORIZED, "invalid API key".to_string());
    }
    let url = format!("{}/transcribe", state.config.backend_url);

    // Prefer inline audio payload; fall back to URL if provided
    let payload = if let Some(audio) = req.audio {
        serde_json::json!({
            "audio": audio,
            "filename": req.filename.unwrap_or_else(|| "input.wav".to_string()),
            "response_format": req.response_format.unwrap_or_else(|| "text".to_string()),
            "timestamps": req.timestamps.unwrap_or(false),
        })
    } else if let Some(audio_url) = req.audio_url {
        serde_json::json!({ "audio_url": audio_url })
    } else {
        return (
            StatusCode::BAD_REQUEST,
            "missing 'audio' (base64) or 'audio_url'".to_string(),
        );
    };

    let mut request = state.client.post(&url).json(&payload);
    if let Some(key) = &state.config.api_key {
        request = request.header("x-api-key", key);
    }
    match request.send().await {
        Ok(resp) => {
            let status = resp.status();
            match resp.text().await {
                Ok(body) => (status, body),
                Err(err) => {
                    error!("backend read error: {}", err);
                    (StatusCode::BAD_GATEWAY, "backend read error".into())
                }
            }
        }
        Err(err) => {
            error!("backend error: {}", err);
            (StatusCode::BAD_GATEWAY, "backend error".into())
        }
    }
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt::init();
    dotenv::dotenv().ok();

    let cfg = Arc::new(config::Config::load());
    let client = Client::new();

    // Ensure backend subprocess is running
    if let Err(e) = backend::ensure_backend_running(&cfg.backend, &client).await {
        error!("failed to start backend: {}", e);
    }

    let state = Arc::new(AppState {
        config: cfg.clone(),
        client: client.clone(),
        ready: Arc::new(RwLock::new(false)),
    });

    // Start health-check loop for backend subprocess
    let health_cfg = cfg.backend.clone();
    let health_client = client.clone();
    tokio::spawn(async move {
        backend::health_check_loop(health_cfg, health_client).await;
    });

    let preload_state = state.clone();
    tokio::spawn(async move {
        if preload_state.config.preload {
            // Wait a bit for container to be ready
            tokio::time::sleep(std::time::Duration::from_secs(5)).await;
            if call_backend_health(&preload_state).await.is_ok() {
                *preload_state.ready.write().await = true;
                info!("backend warmed");
            }
        } else {
            *preload_state.ready.write().await = true;
        }
    });

    let app = Router::new()
        .route("/health", get(health))
        .route("/ready", get(ready))
        .route("/warm", post(warm))
        .route("/transcribe", post(transcribe))
        // Allow large audio payloads
        .layer(DefaultBodyLimit::max(50 * 1024 * 1024))
        .layer(CorsLayer::permissive())
        .with_state(state.clone());

    let addr: SocketAddr = format!("{}:{}", state.config.api_host, state.config.api_port)
        .parse()
        .unwrap_or_else(|e| {
            error!("Invalid bind address: {}", e);
            SocketAddr::from(([0, 0, 0, 0], 7100))
        });
    info!(
        "listening on {}, proxying to {}",
        addr, state.config.backend_url
    );
    let listener = TcpListener::bind(&addr).await.unwrap();
    axum::serve(listener, app).await.unwrap();
}

async fn call_backend_health(state: &AppState) -> Result<(), String> {
    let url = format!("{}/ready", state.config.backend_url);
    let mut request = state.client.get(url);
    if let Some(key) = &state.config.api_key {
        request = request.header("x-api-key", key);
    }
    match request.send().await {
        Ok(resp) if resp.status().is_success() => Ok(()),
        Ok(_) => Err("backend unhealthy".to_string()),
        Err(e) => Err(e.to_string()),
    }
}

fn authorized(state: &AppState, headers: &HeaderMap) -> bool {
    let Some(expected) = &state.config.api_key else {
        return true;
    };
    let direct = headers.get("x-api-key").and_then(|v| v.to_str().ok());
    let bearer = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "));
    direct == Some(expected.as_str()) || bearer == Some(expected.as_str())
}
