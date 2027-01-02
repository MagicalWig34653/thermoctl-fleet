CREATE TABLE "apartments" (
	id VARCHAR(128) NOT NULL, 
	token_hash VARCHAR(64), 
	property_id INTEGER, 
	label VARCHAR(255) NOT NULL, 
	floor VARCHAR(64), 
	orientation VARCHAR(64), 
	state VARCHAR(32) NOT NULL, 
	heating_circuits INTEGER NOT NULL, 
	pilot_mode BOOLEAN DEFAULT 0 NOT NULL, reauth_old_token_hash VARCHAR(64), rotation_nonce_hash VARCHAR(64), rotation_nonce_expires_at DATETIME, rotation_nonce_consumed_at DATETIME, zigbee_topology_at DATETIME, zigbee_topology_json TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_apartments_property_id FOREIGN KEY(property_id) REFERENCES properties (id)
);
CREATE TABLE "ui_users" (
	id INTEGER NOT NULL, 
	username VARCHAR(255) NOT NULL, 
	password_hash TEXT NOT NULL, 
	totp_secret TEXT NOT NULL, 
	last_totp_step INTEGER, 
	failed_attempts INTEGER DEFAULT 0 NOT NULL, 
	locked_until DATETIME, 
	failure_window_started_at DATETIME, 
	created_at DATETIME NOT NULL, 
	role_id INTEGER NOT NULL, display_name VARCHAR(120), email VARCHAR(254), 
	PRIMARY KEY (id), 
	CONSTRAINT fk_ui_users_role_id FOREIGN KEY(role_id) REFERENCES ui_roles (id)
);
CREATE TABLE alarms (
	id INTEGER NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	urgency VARCHAR(16) NOT NULL, 
	raised_at DATETIME NOT NULL, 
	cleared_at DATETIME, 
	snoozed_until DATETIME, 
	raise_notified BOOLEAN DEFAULT 0 NOT NULL, 
	clear_notified BOOLEAN DEFAULT 0 NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE alembic_version (
	version_num VARCHAR(32) NOT NULL, 
	CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);
CREATE TABLE assignments (
	id INTEGER NOT NULL, 
	device_id VARCHAR(128) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	started_at DATETIME NOT NULL, 
	ended_at DATETIME, 
	reason VARCHAR(500) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE backups (
	id INTEGER NOT NULL, 
	backup_id VARCHAR(64) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	created_at DATETIME NOT NULL, 
	size_bytes INTEGER NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	storage_path VARCHAR(512) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE command_log_excerpts (
	id INTEGER NOT NULL, 
	command_id VARCHAR(64) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	lines_json TEXT NOT NULL, 
	dropped_lines INTEGER NOT NULL, 
	source VARCHAR(255) NOT NULL, 
	captured_at DATETIME NOT NULL, 
	received_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE commands (
	id INTEGER NOT NULL, 
	command_id VARCHAR(64) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	command_type VARCHAR(32) NOT NULL, 
	lines INTEGER, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	created_by VARCHAR(255) NOT NULL, 
	protocol_version INTEGER NOT NULL, 
	delivered_at DATETIME, 
	successful BOOLEAN, 
	duration_s FLOAT, 
	error_text TEXT, 
	result_received_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE desired_state_outcomes (
	id INTEGER NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	revision INTEGER NOT NULL, 
	successful BOOLEAN NOT NULL, 
	reason TEXT NOT NULL, 
	service VARCHAR(32), 
	reported_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE desired_states (
	id INTEGER NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	revision INTEGER NOT NULL, 
	state_json TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	created_by VARCHAR(255) NOT NULL, 
	reason VARCHAR(500) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_desired_states_apartment_revision UNIQUE (apartment_id, revision)
);
CREATE TABLE device_registration_throttle (
	ip VARCHAR(64) NOT NULL, 
	purpose VARCHAR(32) NOT NULL, 
	failures INTEGER DEFAULT 0 NOT NULL, 
	window_started_at DATETIME NOT NULL, 
	blocked_until DATETIME, 
	PRIMARY KEY (ip, purpose)
);
CREATE TABLE device_registrations (
	id INTEGER NOT NULL, 
	device_id VARCHAR(128) NOT NULL, 
	code_hash VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used_at DATETIME, 
	public_key VARCHAR(255), 
	verification_code VARCHAR(64), 
	reported_at DATETIME, 
	confirmed_at DATETIME, 
	confirmed_by VARCHAR(255), 
	apartment_id VARCHAR(128), 
	failed_confirmation_attempts INTEGER DEFAULT 0 NOT NULL, 
	invalidated_at DATETIME, 
	token_issued_at DATETIME, external_id VARCHAR(64), token_nonce_hash VARCHAR(64), token_nonce_expires_at DATETIME, token_nonce_consumed_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE devices (
	id VARCHAR(128) NOT NULL, 
	model VARCHAR(128) NOT NULL, 
	acquisition_date DATE NOT NULL, 
	public_key_fingerprint VARCHAR(255), 
	image_version VARCHAR(64) NOT NULL, 
	watchdog_version VARCHAR(64) NOT NULL, 
	state VARCHAR(32) NOT NULL, age_recipient VARCHAR(200), 
	PRIMARY KEY (id)
);
CREATE TABLE diagnostic_bundles (
	id INTEGER NOT NULL, 
	bundle_id VARCHAR(64) NOT NULL, 
	command_id VARCHAR(64) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	created_at DATETIME NOT NULL, 
	size_bytes INTEGER NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	storage_path VARCHAR(512) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE events (
	id INTEGER NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	schluessel VARCHAR(255) NOT NULL, 
	schwere VARCHAR(64) NOT NULL, 
	fault_kind VARCHAR(32), 
	received_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE external_backups (
	id INTEGER NOT NULL, 
	backup_id VARCHAR(64) NOT NULL, 
	instance_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	size_bytes INTEGER NOT NULL, 
	content_hash VARCHAR(64) NOT NULL, 
	storage_path VARCHAR(512) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE external_instances (
	id INTEGER NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	pairing_code_hash VARCHAR(64), 
	pairing_expires_at DATETIME, 
	token_hash VARCHAR(64), 
	created_by INTEGER, 
	created_at DATETIME NOT NULL, 
	paired_at DATETIME, 
	last_seen_at DATETIME, 
	thermoctl_version VARCHAR(64), 
	platform VARCHAR(32), 
	health VARCHAR(16), 
	room_count INTEGER, 
	ended_at DATETIME, 
	ended_by VARCHAR(16), backup_requested_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (pairing_code_hash), 
	UNIQUE (token_hash)
);
CREATE TABLE fault_acknowledgements (
	id INTEGER NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	fault_kind VARCHAR(32) NOT NULL, 
	zone VARCHAR(255) NOT NULL, 
	since DATETIME NOT NULL, 
	acknowledged_by VARCHAR(255) NOT NULL, 
	acknowledged_at DATETIME NOT NULL, 
	note VARCHAR(500), 
	PRIMARY KEY (id)
);
CREATE TABLE fleet_epoch (
	id INTEGER NOT NULL, 
	epoch VARCHAR(32) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE fleet_settings (
	name VARCHAR(64) NOT NULL, 
	value TEXT NOT NULL, 
	PRIMARY KEY (name)
);
CREATE TABLE heartbeats (
	id INTEGER NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	received_at DATETIME NOT NULL, 
	sent_at DATETIME NOT NULL, 
	protocol_version INTEGER NOT NULL, 
	payload_json TEXT NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE inventory_audit_log (
	id INTEGER NOT NULL, 
	timestamp DATETIME NOT NULL, 
	ui_username VARCHAR(255) NOT NULL, 
	entity_type VARCHAR(32) NOT NULL, 
	entity_id VARCHAR(128) NOT NULL, 
	action VARCHAR(64) NOT NULL, 
	reason VARCHAR(500), 
	before_json TEXT, 
	after_json TEXT, 
	PRIMARY KEY (id)
);
CREATE TABLE maintenance_audit (
	id INTEGER NOT NULL, 
	at DATETIME NOT NULL, 
	person VARCHAR(255) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	grant_id VARCHAR(32), 
	tool VARCHAR(32) NOT NULL, 
	status VARCHAR(32) NOT NULL, command TEXT, exit_code INTEGER, 
	PRIMARY KEY (id)
);
CREATE TABLE maintenance_grants (
	grant_id VARCHAR(32) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	user_id INTEGER NOT NULL, 
	username VARCHAR(255) NOT NULL, 
	reason VARCHAR(500) NOT NULL, 
	classes VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	revoked_by VARCHAR(255), 
	payload TEXT NOT NULL, 
	signature VARCHAR(128) NOT NULL, 
	PRIMARY KEY (grant_id)
);
CREATE TABLE maintenance_mcp_tokens (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (token_hash)
);
CREATE TABLE maintenance_requests (
	request_id VARCHAR(32) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	body TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	delivered_at DATETIME, 
	result_json TEXT, 
	result_at DATETIME, 
	PRIMARY KEY (request_id)
);
CREATE TABLE pending_restores (
	id VARCHAR(64) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	device_id VARCHAR(128) NOT NULL, 
	backup_id VARCHAR(64) NOT NULL, 
	key_block BLOB NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	created_by VARCHAR(255) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE properties (
	id INTEGER NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	address VARCHAR(255) NOT NULL, 
	notes TEXT, 
	PRIMARY KEY (id)
);
CREATE TABLE restore_statuses (
	apartment_id VARCHAR(128) NOT NULL, 
	backup_id VARCHAR(64) NOT NULL, 
	backup_created_at DATETIME NOT NULL, 
	requested_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	reason VARCHAR(32), 
	changed_at DATETIME NOT NULL, 
	PRIMARY KEY (apartment_id)
);
CREATE TABLE rollout_apartments (
	id INTEGER NOT NULL, 
	rollout_id VARCHAR(64) NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	position INTEGER NOT NULL, 
	is_pilot BOOLEAN NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	revision INTEGER, 
	started_at DATETIME, 
	converged_at DATETIME, 
	last_outcome_reason TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_rollout_apartments_rollout_apartment UNIQUE (rollout_id, apartment_id), 
	FOREIGN KEY(rollout_id) REFERENCES rollouts (id)
);
CREATE TABLE rollouts (
	id VARCHAR(64) NOT NULL, 
	service VARCHAR(32) NOT NULL, 
	version VARCHAR(128) NOT NULL, 
	digest VARCHAR(128) NOT NULL, 
	stagger_hours FLOAT NOT NULL, 
	timeout_hours FLOAT NOT NULL, 
	state VARCHAR(32) NOT NULL, 
	stopped_reason TEXT, 
	pilot_converged_at DATETIME, 
	created_at DATETIME NOT NULL, 
	created_by VARCHAR(255) NOT NULL, 
	reason VARCHAR(500) NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE storage_wear_days (
	id INTEGER NOT NULL, 
	apartment_id VARCHAR(128) NOT NULL, 
	day DATE NOT NULL, 
	medium VARCHAR(8) NOT NULL, 
	life_time_a INTEGER, 
	life_time_b INTEGER, 
	pre_eol INTEGER, 
	fs_errors INTEGER, 
	written_bytes BIGINT NOT NULL, 
	last_counter BIGINT, 
	last_sent_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE ui_invitations (
	id INTEGER NOT NULL, 
	username VARCHAR(255) NOT NULL, 
	role_id INTEGER NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	created_by INTEGER, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(role_id) REFERENCES ui_roles (id), 
	UNIQUE (token_hash)
);
CREATE TABLE ui_login_throttle (
	ip VARCHAR(64) NOT NULL, 
	failures INTEGER DEFAULT 0 NOT NULL, 
	window_started_at DATETIME NOT NULL, 
	blocked_until DATETIME, 
	PRIMARY KEY (ip)
);
CREATE TABLE ui_role_permissions (
	role_id INTEGER NOT NULL, 
	permission VARCHAR(64) NOT NULL, 
	PRIMARY KEY (role_id, permission), 
	FOREIGN KEY(role_id) REFERENCES ui_roles (id) ON DELETE CASCADE
);
CREATE TABLE ui_roles (
	id INTEGER NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (name)
);
CREATE TABLE ui_sessions (
	id INTEGER NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	user_id INTEGER NOT NULL, 
	csrf_token VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, user_agent VARCHAR(255), reauthenticated_at DATETIME, pending_totp_secret TEXT, 
	PRIMARY KEY (id)
);
CREATE TABLE webauthn_challenges (
	id INTEGER NOT NULL, 
	purpose VARCHAR(32) NOT NULL, 
	user_id INTEGER, 
	challenge BLOB NOT NULL, 
	binding VARCHAR(255) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed BOOLEAN DEFAULT 0 NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE webauthn_credentials (
	id BLOB NOT NULL, 
	user_id INTEGER NOT NULL, 
	public_key BLOB NOT NULL, 
	sign_count INTEGER DEFAULT 0 NOT NULL, 
	transports TEXT, 
	label VARCHAR(255) NOT NULL, 
	created_at DATETIME NOT NULL, 
	last_used_at DATETIME, 
	PRIMARY KEY (id)
);
INSERT INTO "alembic_version" VALUES('0028');
INSERT INTO "fleet_epoch" VALUES(1,'00000000000000000000000000000000','2026-01-01 00:00:00.000000');
INSERT INTO "ui_role_permissions" VALUES(1,'backups.manage');
INSERT INTO "ui_role_permissions" VALUES(1,'commands.send');
INSERT INTO "ui_role_permissions" VALUES(1,'desired_state.edit');
INSERT INTO "ui_role_permissions" VALUES(1,'faults.acknowledge');
INSERT INTO "ui_role_permissions" VALUES(1,'inventory.manage');
INSERT INTO "ui_role_permissions" VALUES(1,'maintenance.mcp');
INSERT INTO "ui_role_permissions" VALUES(1,'pilot_mode.set');
INSERT INTO "ui_role_permissions" VALUES(1,'rollouts.manage');
INSERT INTO "ui_role_permissions" VALUES(1,'settings.manage');
INSERT INTO "ui_role_permissions" VALUES(1,'tenant_change');
INSERT INTO "ui_role_permissions" VALUES(1,'users.manage');
INSERT INTO "ui_role_permissions" VALUES(1,'view');
INSERT INTO "ui_roles" VALUES(1,'Administrator','2026-01-01 00:00:00.000000');
CREATE INDEX ix_alarms_apartment_id ON alarms (apartment_id);
CREATE INDEX ix_apartments_property_id ON apartments (property_id);
CREATE INDEX ix_assignments_apartment_id ON assignments (apartment_id);
CREATE INDEX ix_assignments_device_id ON assignments (device_id);
CREATE INDEX ix_backups_apartment_id ON backups (apartment_id);
CREATE INDEX ix_command_log_excerpts_apartment_id ON command_log_excerpts (apartment_id);
CREATE INDEX ix_commands_apartment_id ON commands (apartment_id);
CREATE INDEX ix_desired_state_outcomes_apartment_id ON desired_state_outcomes (apartment_id);
CREATE INDEX ix_desired_states_apartment_id ON desired_states (apartment_id);
CREATE INDEX ix_device_registrations_apartment_id ON device_registrations (apartment_id);
CREATE INDEX ix_device_registrations_code_hash ON device_registrations (code_hash);
CREATE INDEX ix_device_registrations_device_id ON device_registrations (device_id);
CREATE INDEX ix_diagnostic_bundles_apartment_id ON diagnostic_bundles (apartment_id);
CREATE INDEX ix_events_apartment_id ON events (apartment_id);
CREATE INDEX ix_external_backups_instance_id ON external_backups (instance_id);
CREATE INDEX ix_fault_acknowledgements_apartment_id ON fault_acknowledgements (apartment_id);
CREATE INDEX ix_heartbeats_apartment_id ON heartbeats (apartment_id);
CREATE INDEX ix_inventory_audit_log_entity ON inventory_audit_log (entity_type, entity_id);
CREATE INDEX ix_maintenance_audit_apartment_id ON maintenance_audit (apartment_id);
CREATE INDEX ix_maintenance_grants_apartment_id ON maintenance_grants (apartment_id);
CREATE INDEX ix_maintenance_mcp_tokens_user_id ON maintenance_mcp_tokens (user_id);
CREATE INDEX ix_maintenance_requests_apartment_id ON maintenance_requests (apartment_id);
CREATE INDEX ix_pending_restores_apartment_id ON pending_restores (apartment_id);
CREATE INDEX ix_rollout_apartments_apartment_id ON rollout_apartments (apartment_id);
CREATE INDEX ix_rollout_apartments_rollout_id ON rollout_apartments (rollout_id);
CREATE INDEX ix_ui_invitations_role_id ON ui_invitations (role_id);
CREATE INDEX ix_ui_sessions_user_id ON ui_sessions (user_id);
CREATE INDEX ix_ui_users_role_id ON ui_users (role_id);
CREATE INDEX ix_webauthn_challenges_binding ON webauthn_challenges (binding);
CREATE INDEX ix_webauthn_challenges_user_id ON webauthn_challenges (user_id);
CREATE INDEX ix_webauthn_credentials_user_id ON webauthn_credentials (user_id);
CREATE UNIQUE INDEX ix_apartments_token_hash ON apartments (token_hash);
CREATE UNIQUE INDEX ix_backups_backup_id ON backups (backup_id);
CREATE UNIQUE INDEX ix_command_log_excerpts_command_id ON command_log_excerpts (command_id);
CREATE UNIQUE INDEX ix_commands_command_id ON commands (command_id);
CREATE UNIQUE INDEX ix_device_registrations_external_id ON device_registrations (external_id);
CREATE UNIQUE INDEX ix_diagnostic_bundles_bundle_id ON diagnostic_bundles (bundle_id);
CREATE UNIQUE INDEX ix_diagnostic_bundles_command_id ON diagnostic_bundles (command_id);
CREATE UNIQUE INDEX ix_external_backups_backup_id ON external_backups (backup_id);
CREATE UNIQUE INDEX ix_ui_sessions_token_hash ON ui_sessions (token_hash);
CREATE UNIQUE INDEX ix_ui_users_username ON ui_users (username);
CREATE UNIQUE INDEX ux_alarms_apartment_id_kind_open ON alarms (apartment_id, kind) WHERE cleared_at IS NULL;
CREATE UNIQUE INDEX ux_assignments_apartment_id_open ON assignments (apartment_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX ux_assignments_device_id_open ON assignments (device_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX ux_device_registrations_device_id_active ON device_registrations (device_id) WHERE invalidated_at IS NULL AND confirmed_at IS NULL;
CREATE UNIQUE INDEX ux_fault_ack_occurrence ON fault_acknowledgements (apartment_id, fault_kind, zone, since);
CREATE UNIQUE INDEX ux_heartbeats_apartment_id_sent_at ON heartbeats (apartment_id, sent_at);
CREATE UNIQUE INDEX ux_storage_wear_days_apartment_id_day ON storage_wear_days (apartment_id, day);
