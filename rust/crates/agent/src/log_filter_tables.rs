// Generated from `agent/log_filter.py`'s tables; see `log_filter.rs`.

const INFO_FIXED_MESSAGES: &[&str] = &[
    "MQTT-Empfang ist deaktiviert",
    "MQTT-Verbindung hergestellt",
    "Verbund: aktive Rolle verloren -- jetzt in Bereitschaft",
    "Verbund: aktive Rolle übernommen",
    "thermoctl startet",
];

const WARN_FIXED_MESSAGES: &[&str] = &[
    "Aktor an nicht verdrahteter Anbindung wird nicht geschaltet",
    "Altsystem-Nutzlast ist nicht als UTF-8 lesbar",
    "Altsystem-Temperaturwert ist nicht lesbar",
    "Altsystem-Topic ohne lesbare Thermostat-Kennung",
    "Anspruch auf die aktive Rolle vor dem ersten Schattenzyklus fehlgeschlagen -- nächster Versuch mit dem ersten Durchlauf",
    "Befehl für unbekannte Zone verworfen",
    "Das Schema wurde nicht über Alembic angelegt, der Versionsvergleich entfällt",
    "Der Dienst ist im Netz erreichbar, aber THERMOCTL_SECURE_COOKIES ist aus. Sitzungscookies gehen dann auch unverschlüsselt hinaus. Hinter TLS gehört THERMOCTL_SECURE_COOKIES=true; ohne TLS gehört die Bindung auf 127.0.0.1.",
    "Fenster-Alarm konnte nicht an Home Assistant gesendet werden",
    "Geraetefaehigkeit fehlt in der Nachschlagetabelle",
    "MQTT-Nachricht kann ohne Verbindung nicht veroeffentlicht werden",
    "MQTT-Nachricht konnte nicht verarbeitet werden",
    "MQTT-Verbindung bricht sofort wieder ab. Haeufigste Ursache: ein zweiter Client mit derselben Kennung -- dann werfen sich beide gegenseitig hinaus, endlos. Jede Instanz braucht eine eigene THERMOCTL_MQTT_CLIENT_ID.",
    "MQTT-Verbindung verloren; neuer Versuch folgt",
    "Meross-Anmeldung abgelehnt -- Aktoren bleiben diesen Zyklus unerreichbar",
    "Meross-Geräteliste nicht abrufbar",
    "Messwertfähigkeit fehlt in der Nachschlagetabelle",
    "Nachtstunden sind kein Array und werden als leer behandelt",
    "Nachtstunden sind kein gültiges JSON und werden als leer behandelt",
    "Schalt-Protokolleintrag konnte nicht geschrieben werden",
    "Schattenzyklus fehlgeschlagen -- nächster Versuch folgt",
    "Schattenzyklus für eine Zone gescheitert — übrige Zonen laufen weiter",
    "Sonnenprognose nicht erreichbar -- keine Absenkung in diesem Zyklus",
    "Störungsmeldung konnte nicht an Home Assistant gesendet werden",
    "Störungsmeldung konnte nicht an den Webhook gesendet werden",
    "Testmeldung von thermoctl: Dies ist eine Testmeldung. Keine Störung liegt vor.",
    "Thermostatventil an nicht verdrahteter Anbindung wird nicht geschaltet",
    "Trockenlauf: Schaltbefehl abgewiesen, obwohl der Aufrufer ihn verlangt hat",
    "Unsicherer Schreibkanal wird nicht gesendet",
    "Wert aus Bediengeraetekanal abgewiesen",
    "Zigbee2MQTT-Brücke nicht erreichbar: Die Verbindung zur Zigbee2MQTT-Brücke ist ausgefallen.",
    "Zigbee2MQTT-Brücke wieder erreichbar: Die Verbindung zur Zigbee2MQTT-Brücke ist wiederhergestellt.",
    "Zigbee2MQTT-Erreichbarkeit enthält keinen Zustand",
    "Zigbee2MQTT-Erreichbarkeit ist kein gültiges JSON",
    "Zigbee2MQTT-Geraeteliste ist ungültig",
    "Zigbee2MQTT-Nutzlast ist kein gueltiges JSON",
];

const COMMAND_KINDS: &[&str] = &[
    "boost",
    "cancel_override",
    "mode",
    "operating_mode",
    "parameter",
    "setpoint",
];

const COMMAND_KINDS_WITHOUT_KEY: &[&str] = &[
    "boost",
    "cancel_override",
    "operating_mode",
    "setpoint",
];

const KNOWN_PARAMETER_NAMES: &[&str] = &[
    "hysteresis_k",
    "min_off_seconds",
    "min_on_seconds",
    "pi_enabled",
    "pi_gain_per_k",
    "pi_integral_time_minutes",
    "pi_min_off_seconds",
    "pi_min_on_seconds",
    "sensor_timeout_seconds",
    "solar_setback_max_k",
    "temperature_offset_k",
    "valve_protection_duration_minutes",
    "valve_protection_enabled",
    "valve_protection_interval_days",
    "window_resume_delay_seconds",
];

const LEGACY_ATTRIBUTES: &[&str] = &[
    "availability",
    "preset_mode",
    "temperatureActual",
    "temperatureTarget",
    "thermostatActualState",
    "thermostatActualStateHA",
    "thermostatTargetState",
];

const ALWAYS_MASKED_KEYS: &[&str] = &[
    "anbindung",
    "befehl",
    "client_id",
    "device_name",
    "ergebnis",
    "fehler",
    "geraet",
    "grund",
    "hinweis",
    "kontakt",
    "merkmal",
    "messwert",
    "mieter",
    "name",
    "note",
    "username",
    "value",
    "wert",
    "zone_name",
];

/// Keys kept verbatim, but only in this shape.
const SAFE_KEY_SHAPES: &[(&str, &str)] = &[
    ("schluessel", r#"^[\p{L}\p{N}_:äöüÄÖÜß-]+$"#),
    ("schwere", "^(stoerung|entwarnung|test)$"),
    ("zone_id", r#"^\d+$"#),
    ("host", r#"^[\p{L}\p{N}_.-]+$"#),
    ("port", r#"^\d+$"#),
    ("bind", r#"^[\p{L}\p{N}_.-]+:\d+$"#),
    ("instanz", r#"^[\p{L}\p{N}_.-]+$"#),
    ("faehigkeitscode", r#"^[\p{L}\p{N}_-]+$"#),
    ("wartezeit_s", r#"^\d+(?:\.\d+)?$"#),
    ("verbindungsdauer_s", r#"^\d+(?:\.\d+)?$"#),
];

/// Pattern and the groups replaced by a placeholder.
const WARN_TEMPLATES: &[(&str, &[(&str, &str)])] = &[
    (
        r#"^Sensorstörung in (?<zone>.+?): Der Temperaturwert ist veraltet\. Die Zone regelt die Heizung bis auf Weiteres gegen den Frostschutz-Sollwert von (?<temp>-?\d+(?:[.,]\d+)?[\s\x1c-\x1f]?°C)\.$"#,
        &[("zone", "<name>"), ("temp", "<temperatur>")],
    ),
    (
        r#"^Sensorstörung in (?<zone>.+?): Der Zone ist keine Temperaturquelle zugeordnet\. Ohne Temperaturwert kann sie die Heizung nicht gegen den Frostschutz-Sollwert von (?<temp>-?\d+(?:[.,]\d+)?[\s\x1c-\x1f]?°C) regeln\.$"#,
        &[("zone", "<name>"), ("temp", "<temperatur>")],
    ),
    (
        r#"^Sensor in (?<zone>.+?) wieder in Ordnung: Die Temperaturquelle liefert wieder aktuelle Werte\. Die Zone regelt die Heizung wieder normal\.$"#,
        &[("zone", "<name>")],
    ),
    (
        r#"^Messwert in (?<zone>.+?) bewegt sich nicht mehr: Der Temperaturwert hat sich über die eingestellte Dauer nicht verändert\. Das kann ein hängender Sensor sein oder ein tatsächlich sehr stabiler Raum — die Zone regelt unverändert mit diesem Wert weiter, es findet kein Wechsel in den Frostschutz statt\.$"#,
        &[("zone", "<name>")],
    ),
    (
        r#"^Messwert in (?<zone>.+?) bewegt sich wieder: Der Temperaturwert verändert sich wieder — kein Hinweis mehr auf einen festhängenden Sensor\.$"#,
        &[("zone", "<name>")],
    ),
    (
        r#"^Fenster in (?<zone>.+?) vergessen offen: Ein Fenster steht seit Längerem offen, während es draußen kalt genug ist, um den Raum in Richtung Frostschutz auskühlen zu lassen\.$"#,
        &[("zone", "<name>")],
    ),
    (
        r#"^Fenster in (?<zone>.+?) nicht mehr auffällig: Entweder ist das Fenster wieder zu, oder die Außentemperatur liegt wieder über der eingestellten Schwelle\.$"#,
        &[("zone", "<name>")],
    ),
    (
        r#"^Schaltbefehl an (?<device1>.+?) gescheitert: Ein Schaltbefehl an (?<device2>.+?) ist fehlgeschlagen\. Jeder weitere Regelzyklus versucht es erneut, bis er wieder durchgeht\.$"#,
        &[("device1", "<name>"), ("device2", "<name>")],
    ),
    (
        r#"^Schaltbefehl an (?<device1>.+?) geht wieder durch: Schaltbefehle an (?<device2>.+?) werden wieder erfolgreich ausgeführt\.$"#,
        &[("device1", "<name>"), ("device2", "<name>")],
    ),
    (
        "^(?<zone1>.+?): (?:Raum wird nicht warm|Temperatur wirkt falsch|Raum zu warm|Anderes Problem): Raum: (?<zone2>.+?)$",
        &[("zone1", "<name>"), ("zone2", "<name>")],
    ),
    (
        "^Unbrauchbarer Befehl verworfen: (?<exc>.+)$",
        &[("exc", "<wert>")],
    ),
    (
        "^Befehl abgelehnt: (?<exc>.+)$",
        &[("exc", "<wert>")],
    ),
    (
        r#"^THERMOCTL_MIGRATION_LOCK_TIMEOUT_SECONDS=(?<raw>.*?) ist keine Zahl, verwende die Vorgabe von (?<default>\d+)s$"#,
        &[("raw", "<wert>")],
    ),
    (
        r#"^Nachtstunden haben (?<n>\d+) statt acht Slots; lesbare Wochentage werden übernommen$"#,
        &[],
    ),
    (
        r#"^Nachtstunden-Slot (?<weekday>\d+) ist keine Liste und wird verworfen$"#,
        &[],
    ),
    (
        r#"^Ungültige oder doppelte Nachtstunde in Slot (?<weekday>\d+) wird verworfen$"#,
        &[],
    ),
];
