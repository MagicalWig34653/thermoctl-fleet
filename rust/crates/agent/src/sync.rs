//! `threading.Event`.

use std::sync::{Condvar, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

/// A panic elsewhere must not turn every later lock into another one.
pub fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

#[derive(Debug, Default)]
pub struct Event {
    set: Mutex<bool>,
    changed: Condvar,
}

impl Event {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn set(&self) {
        *lock(&self.set) = true;
        self.changed.notify_all();
    }

    pub fn clear(&self) {
        *lock(&self.set) = false;
    }

    pub fn is_set(&self) -> bool {
        *lock(&self.set)
    }

    /// Returns once set or after `timeout`; `true` if set.
    pub fn wait(&self, timeout: Duration) -> bool {
        let guard = lock(&self.set);
        let (guard, _) = self
            .changed
            .wait_timeout_while(guard, timeout, |set| !*set)
            .unwrap_or_else(PoisonError::into_inner);
        *guard
    }
}

/// The one lock for everything that changes containers or takes a backup. Unlike
/// a `Mutex` it can be waited for with a limit.
#[derive(Debug, Default)]
pub struct AgentLock {
    held: Mutex<bool>,
    free: Condvar,
}

#[derive(Debug)]
pub struct AgentLockGuard<'a>(&'a AgentLock);

impl AgentLock {
    pub fn lock(&self) -> AgentLockGuard<'_> {
        let mut held = lock(&self.held);
        while *held {
            held = self.free.wait(held).unwrap_or_else(PoisonError::into_inner);
        }
        *held = true;
        AgentLockGuard(self)
    }

    pub fn lock_within(&self, limit: Duration) -> Option<AgentLockGuard<'_>> {
        let (mut held, timed_out) = self
            .free
            .wait_timeout_while(lock(&self.held), limit, |held| *held)
            .unwrap_or_else(PoisonError::into_inner);
        if timed_out.timed_out() && *held {
            return None;
        }
        *held = true;
        Some(AgentLockGuard(self))
    }
}

impl Drop for AgentLockGuard<'_> {
    fn drop(&mut self) {
        *lock(&self.0.held) = false;
        self.0.free.notify_one();
    }
}
