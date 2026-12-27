//! A container engine that only answers what a test tells it to, on a Unix
//! socket. One request per connection.

use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use super::TempDir;
use super::tls::{Reply, Seen};

pub struct FakeDocker {
    directory: TempDir,
    requests: Arc<Mutex<Vec<Seen>>>,
}

/// The engine's multiplexed log format: one frame per chunk.
pub fn frames(chunks: &[&str]) -> Vec<u8> {
    let mut out = Vec::new();
    for chunk in chunks {
        out.extend([1, 0, 0, 0]);
        out.extend(u32::try_from(chunk.len()).unwrap().to_be_bytes());
        out.extend(chunk.as_bytes());
    }
    out
}

impl FakeDocker {
    pub fn start(handler: impl Fn(&Seen) -> Reply + Send + 'static) -> Self {
        let directory = TempDir::new();
        let listener = UnixListener::bind(directory.path().join("docker.sock")).unwrap();
        let requests = Arc::new(Mutex::new(Vec::new()));
        let record = requests.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                if reader.read_line(&mut line).unwrap() == 0 {
                    continue;
                }
                let mut words = line.split_whitespace();
                let method = words.next().unwrap().to_owned();
                let target = words.next().unwrap().to_owned();
                let mut headers = Vec::new();
                loop {
                    let mut header = String::new();
                    reader.read_line(&mut header).unwrap();
                    let Some((name, value)) = header.trim_end().split_once(':') else {
                        break;
                    };
                    headers.push((name.to_lowercase(), value.trim().to_owned()));
                }
                let length = headers
                    .iter()
                    .find(|(name, _)| name == "content-length")
                    .map_or(0, |(_, value)| value.parse().unwrap());
                let mut body = vec![0; length];
                reader.read_exact(&mut body).unwrap();
                let seen = Seen {
                    method,
                    target,
                    headers,
                    body,
                };
                record.lock().unwrap().push(seen.clone());
                let reply = handler(&seen);
                let mut head = format!(
                    "HTTP/1.1 {} X\r\nConnection: close\r\nContent-Length: {}\r\n",
                    reply.status,
                    reply.body.len()
                );
                for (name, value) in &reply.headers {
                    head.push_str(&format!("{name}: {value}\r\n"));
                }
                let _ = stream.write_all(format!("{head}\r\n").as_bytes());
                let _ = stream.write_all(&reply.body);
            }
        });
        Self {
            directory,
            requests,
        }
    }

    pub fn socket(&self) -> PathBuf {
        Path::join(self.directory.path(), "docker.sock")
    }

    pub fn seen(&self) -> Vec<Seen> {
        self.requests.lock().unwrap().clone()
    }
}
