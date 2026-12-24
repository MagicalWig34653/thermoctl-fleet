//! Alarm channels: webhook, SMTP, or the log when neither is configured.
//! A message carries apartment, alarm kind, urgency and times only.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use lettre::message::{Mailbox, header::ContentType};
use lettre::transport::smtp::authentication::Credentials;
use lettre::transport::smtp::client::{Tls, TlsParameters};
use lettre::{Address, Message, SmtpTransport, Transport};
use serde::Serialize;

use crate::alarms::AlarmNotification;
use crate::settings::{Env, SettingsError, read_settings};
use crate::store::Store;

const WEBHOOK_URLS: &str = "FLEET_ALERT_WEBHOOK_URLS";
const SMTP_HOST: &str = "FLEET_ALERT_SMTP_HOST";
const SMTP_PORT: &str = "FLEET_ALERT_SMTP_PORT";
const SMTP_USER: &str = "FLEET_ALERT_SMTP_USER";
const SMTP_PASSWORD: &str = "FLEET_ALERT_SMTP_PASSWORD";
const SMTP_FROM: &str = "FLEET_ALERT_SMTP_FROM";
const SMTP_TO: &str = "FLEET_ALERT_SMTP_TO";
const SMTP_TLS_MODE: &str = "FLEET_ALERT_SMTP_TLS_MODE";
const SMTP_ALLOW_PLAINTEXT: &str = "FLEET_ALERT_SMTP_ALLOW_PLAINTEXT";
const TIMEOUT: Duration = Duration::from_secs(10);

/// A channel. `notify` blocks; call it off the async threads. The error text
/// never carries an address: a webhook URL often holds its token.
pub trait Notifier: Send + Sync {
    fn notify(&self, notification: &AlarmNotification) -> Result<(), String>;
    /// A message that is no apartment alarm, such as a locked account.
    fn notify_raw(&self, subject: &str, payload: &[(&str, &str)]) -> Result<(), String>;
}

pub type Notifiers = Vec<Arc<dyn Notifier>>;

#[derive(Serialize)]
struct WebhookBody<'a> {
    apartment: &'a str,
    alarm_kind: &'a str,
    urgency: &'a str,
    event: &'a str,
    raised_at: String,
    cleared_at: Option<String>,
}

fn webhook_body(n: &AlarmNotification) -> WebhookBody<'_> {
    WebhookBody {
        apartment: &n.apartment_id,
        alarm_kind: n.kind.as_str(),
        urgency: n.urgency.as_str(),
        event: if n.cleared_at.is_some() {
            "cleared"
        } else {
            "raised"
        },
        raised_at: n.raised_at.isoformat_utc(),
        cleared_at: n.cleared_at.map(|t| t.isoformat_utc()),
    }
}

struct LogNotifier;

impl Notifier for LogNotifier {
    fn notify(&self, n: &AlarmNotification) -> Result<(), String> {
        let body = webhook_body(n);
        tracing::warn!(
            apartment = body.apartment,
            kind = body.alarm_kind,
            urgency = body.urgency,
            raised_at = body.raised_at,
            cleared_at = body.cleared_at,
            "Alarm {}",
            body.event
        );
        Ok(())
    }

    fn notify_raw(&self, subject: &str, payload: &[(&str, &str)]) -> Result<(), String> {
        tracing::warn!("{subject}: {payload:?}");
        Ok(())
    }
}

struct Webhooks(Vec<String>);

/// Host of a URL for error texts, never path, query or user info.
fn host_of(url: &str) -> &str {
    let rest = url.split_once("://").map_or("", |(_, rest)| rest);
    let authority = rest.split(['/', '?', '#']).next().unwrap_or_default();
    authority.rsplit('@').next().unwrap_or_default()
}

impl Notifier for Webhooks {
    /// Tries every URL; one failing does not skip the others.
    fn notify(&self, notification: &AlarmNotification) -> Result<(), String> {
        let body = serde_json::to_string(&webhook_body(notification))
            .map_err(|_| "cannot serialize the notification".to_owned())?;
        self.post(&body)
    }

    fn notify_raw(&self, _subject: &str, payload: &[(&str, &str)]) -> Result<(), String> {
        let body: serde_json::Map<String, serde_json::Value> = payload
            .iter()
            .map(|&(key, value)| (key.to_owned(), value.into()))
            .collect();
        self.post(&serde_json::Value::Object(body).to_string())
    }
}

impl Webhooks {
    fn post(&self, body: &str) -> Result<(), String> {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .timeout_global(Some(TIMEOUT))
            .max_redirects(0)
            .max_redirects_will_error(false)
            .http_status_as_error(false)
            .build()
            .into();
        let mut failures = Vec::new();
        for (index, url) in self.0.iter().enumerate() {
            let result = agent
                .post(url)
                .content_type("application/json")
                .send(body);
            let failure = match result {
                Ok(response) if response.status().is_success() => continue,
                Ok(response) => format!("HTTP {}", response.status().as_u16()),
                Err(_) => "not reachable".to_owned(),
            };
            failures.push(format!("webhook #{index} ({}): {failure}", host_of(url)));
        }
        if failures.is_empty() {
            Ok(())
        } else {
            Err(format!(
                "{} of {} webhook(s) failed: {}",
                failures.len(),
                self.0.len(),
                failures.join("; ")
            ))
        }
    }
}

struct Smtp {
    transport: SmtpTransport,
    from: Mailbox,
    to: Vec<Address>,
}

fn mail_text(n: &AlarmNotification) -> (String, String) {
    let texts = n.kind.texts();
    let raised = n.cleared_at.is_none();
    let (event, headline) = if raised {
        ("Alarm", texts.mail_title.unwrap_or(texts.title))
    } else {
        (
            "Entwarnung",
            texts.mail_cleared_title.unwrap_or(texts.cleared_title),
        )
    };
    let place = n.place.as_deref().unwrap_or(&n.apartment_id);
    let mut lines = vec![
        format!("{headline}."),
        String::new(),
        format!("Wohnung: {place}"),
        format!(
            "Gemeldet: {}",
            n.raised_at.berlin_text().unwrap_or_default()
        ),
    ];
    if raised {
        lines.insert(3, format!("Dringlichkeit: {}", n.urgency.german()));
    }
    if let Some(cleared) = n.cleared_at {
        lines.push(format!(
            "Beendet: {}",
            cleared.berlin_text().unwrap_or_default()
        ));
    }
    if raised {
        lines.push(String::new());
        lines.push(texts.next_step.to_owned());
    }
    (format!("{event}: {headline} – {place}"), lines.join("\n"))
}

impl Notifier for Smtp {
    fn notify(&self, notification: &AlarmNotification) -> Result<(), String> {
        let (subject, body) = mail_text(notification);
        self.send(subject, body)
    }

    fn notify_raw(&self, subject: &str, payload: &[(&str, &str)]) -> Result<(), String> {
        let lines: Vec<String> = payload.iter().map(|(k, v)| format!("{k}: {v}")).collect();
        self.send(subject.to_owned(), lines.join("\n"))
    }
}

impl Smtp {
    fn send(&self, subject: String, body: String) -> Result<(), String> {
        let mut builder = Message::builder()
            .from(self.from.clone())
            .subject(subject)
            .header(ContentType::TEXT_PLAIN);
        for address in &self.to {
            builder = builder.to(Mailbox::new(None, address.clone()));
        }
        let message = builder
            .body(body + "\n")
            .map_err(|_| "cannot build the message".to_owned())?;
        let formatted = message.formatted();
        // One envelope per recipient: a refused address must not stop the
        // others. The message counts as sent if anyone accepted it.
        let mut failure = None;
        let mut delivered = false;
        for address in &self.to {
            let envelope = lettre::address::Envelope::new(
                Some(self.from.email.clone()),
                vec![address.clone()],
            )
            .map_err(|_| "invalid envelope".to_owned())?;
            match self.transport.send_raw(&envelope, &formatted) {
                Ok(_) => delivered = true,
                Err(error) => {
                    failure = Some(match error.status() {
                        Some(code) => format!("mail server answered {code}"),
                        None => "mail delivery failed".to_owned(),
                    })
                }
            }
        }
        match failure {
            Some(failure) if !delivered => Err(failure),
            _ => Ok(()),
        }
    }
}

fn list(value: &str) -> impl Iterator<Item = &str> {
    value.split(',').map(str::trim).filter(|v| !v.is_empty())
}

fn smtp(
    values: &HashMap<&'static str, String>,
    allow_plaintext: bool,
) -> Result<Option<Smtp>, SettingsError> {
    let error = |text: &str| SettingsError(text.to_owned());
    let Some(host) = values.get(SMTP_HOST) else {
        return Ok(None);
    };
    let (Some(from), Some(to)) = (values.get(SMTP_FROM), values.get(SMTP_TO)) else {
        return Err(error(
            "FLEET_ALERT_SMTP_HOST is set but the sender or the recipients are missing.",
        ));
    };
    let from: Mailbox = from
        .parse()
        .map_err(|_| error("the SMTP sender is not a mail address"))?;
    let to = list(to)
        .map(|a| {
            a.parse::<Address>()
                .map_err(|_| error("an SMTP recipient is not a mail address"))
        })
        .collect::<Result<Vec<_>, _>>()?;
    if to.is_empty() {
        return Err(error(
            "FLEET_ALERT_SMTP_TO must name at least one recipient.",
        ));
    }
    let mode = values.get(SMTP_TLS_MODE).map_or("starttls", String::as_str);
    if !matches!(mode, "starttls" | "implicit" | "plaintext") {
        return Err(error(
            "FLEET_ALERT_SMTP_TLS_MODE is not one of: starttls, implicit, plaintext.",
        ));
    }
    if mode == "plaintext" && !allow_plaintext {
        return Err(error(
            "plaintext SMTP requires FLEET_ALERT_SMTP_ALLOW_PLAINTEXT=true.",
        ));
    }
    let port = match values.get(SMTP_PORT) {
        Some(port) => port
            .trim()
            .parse::<u16>()
            .map_err(|_| error("FLEET_ALERT_SMTP_PORT is not a port number"))?,
        None if mode == "implicit" => 465,
        None => 587,
    };
    let mut builder = SmtpTransport::builder_dangerous(host)
        .port(port)
        .timeout(Some(TIMEOUT));
    if mode != "plaintext" {
        let parameters = TlsParameters::new(host.clone())
            .map_err(|_| error("the SMTP host name is not usable for TLS"))?;
        builder = builder.tls(if mode == "implicit" {
            Tls::Wrapper(parameters)
        } else {
            Tls::Required(parameters)
        });
    }
    if let Some(user) = values.get(SMTP_USER) {
        let password = values.get(SMTP_PASSWORD).cloned().unwrap_or_default();
        builder = builder.credentials(Credentials::new(user.clone(), password));
    }
    Ok(Some(Smtp {
        transport: builder.build(),
        from,
        to,
    }))
}

/// The configured channels, read on every check so that a saved change takes
/// effect. Never empty.
pub async fn configured(
    store: &Store,
    env: &Env,
    warn_if_empty: bool,
) -> Result<Notifiers, SettingsError> {
    let fields = [
        (SMTP_HOST, "", false),
        (SMTP_PORT, "", false),
        (SMTP_FROM, "", false),
        (SMTP_TO, "", false),
        (SMTP_TLS_MODE, "starttls", false),
        (SMTP_USER, "", true),
        (SMTP_PASSWORD, "", true),
        (WEBHOOK_URLS, "", true),
    ];
    let values = read_settings(store, env, &fields).await?;
    let mut notifiers: Notifiers = Vec::new();
    if let Some(urls) = values.get(WEBHOOK_URLS) {
        let urls: Vec<String> = list(urls).map(str::to_owned).collect();
        if !urls.is_empty() {
            notifiers.push(Arc::new(Webhooks(urls)));
        }
    }
    let allow_plaintext = env
        .get(SMTP_ALLOW_PLAINTEXT)
        .is_some_and(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"));
    if let Some(smtp) = smtp(&values, allow_plaintext)? {
        notifiers.push(Arc::new(smtp));
    }
    if notifiers.is_empty() {
        if warn_if_empty {
            tracing::warn!("No alert channel configured; alarms are only recorded and logged.");
        }
        notifiers.push(Arc::new(LogNotifier));
    }
    Ok(notifiers)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::alarms::{AlarmKind, Urgency};
    use crate::time::Micros;

    fn alarm(cleared: bool) -> AlarmNotification {
        let raised = Micros::from_sql_text("2026-10-04 17:46:00.000000").unwrap();
        AlarmNotification {
            apartment_id: "house7-a03".to_owned(),
            kind: AlarmKind::NotReporting,
            urgency: Urgency::High,
            raised_at: raised,
            cleared_at: cleared.then_some(raised),
            place: Some("Parkallee 3 · Wohnung 02".to_owned()),
        }
    }

    #[test]
    fn webhook_body_is_the_python_payload() {
        assert_eq!(
            serde_json::to_string(&webhook_body(&alarm(false))).unwrap(),
            r#"{"apartment":"house7-a03","alarm_kind":"not_reporting","urgency":"high","event":"raised","raised_at":"2026-10-04T17:46:00+00:00","cleared_at":null}"#
        );
    }

    #[test]
    fn mail_text_is_the_german_wording() {
        let (subject, body) = mail_text(&alarm(false));
        assert_eq!(
            subject,
            "Alarm: Wohnung meldet sich nicht – Parkallee 3 · Wohnung 02"
        );
        assert_eq!(
            body,
            "Wohnung meldet sich nicht.\n\nWohnung: Parkallee 3 · Wohnung 02\nDringlichkeit: hoch\n\
             Gemeldet: 04.10.2026, 19:46 Uhr\n\nBitte vor Ort Strom und Netzwerk der Basisstation prüfen."
        );
        let (subject, body) = mail_text(&alarm(true));
        assert!(subject.starts_with("Entwarnung: Wohnung meldet sich wieder"));
        assert!(body.ends_with("Beendet: 04.10.2026, 19:46 Uhr"));
    }

    #[test]
    fn error_texts_name_the_host_only() {
        assert_eq!(
            host_of("https://u:secret@hooks.example/x?t=secret"),
            "hooks.example"
        );
    }
}
