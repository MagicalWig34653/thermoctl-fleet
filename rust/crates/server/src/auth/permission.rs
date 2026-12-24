//! The fixed permission catalogue and the one table that says which `/ui`
//! action needs what. A request whose action is not in the table is refused.

/// What a role can grant. The names are the stored values.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Permission {
    View,
    FaultsAcknowledge,
    CommandsSend,
    BackupsManage,
    TenantChange,
    DesiredStateEdit,
    PilotModeSet,
    InventoryManage,
    RolloutsManage,
    UsersManage,
    SettingsManage,
    MaintenanceMcp,
}

impl Permission {
    pub const ALL: [Permission; 12] = [
        Permission::View,
        Permission::FaultsAcknowledge,
        Permission::CommandsSend,
        Permission::BackupsManage,
        Permission::TenantChange,
        Permission::DesiredStateEdit,
        Permission::PilotModeSet,
        Permission::InventoryManage,
        Permission::RolloutsManage,
        Permission::UsersManage,
        Permission::SettingsManage,
        Permission::MaintenanceMcp,
    ];

    pub fn name(self) -> &'static str {
        match self {
            Self::View => "view",
            Self::FaultsAcknowledge => "faults.acknowledge",
            Self::CommandsSend => "commands.send",
            Self::BackupsManage => "backups.manage",
            Self::TenantChange => "tenant_change",
            Self::DesiredStateEdit => "desired_state.edit",
            Self::PilotModeSet => "pilot_mode.set",
            Self::InventoryManage => "inventory.manage",
            Self::RolloutsManage => "rollouts.manage",
            Self::UsersManage => "users.manage",
            Self::SettingsManage => "settings.manage",
            Self::MaintenanceMcp => "maintenance.mcp",
        }
    }

    /// Unknown names are dropped: they grant nothing.
    pub fn parse(name: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|p| p.name() == name)
    }
}

/// The permissions of one account.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Permissions(u16);

impl Permissions {
    pub fn insert(&mut self, permission: Permission) {
        self.0 |= 1 << permission as u16;
    }

    pub fn has(self, permission: Permission) -> bool {
        self.0 & (1 << permission as u16) != 0
    }
}

/// Who may reach an action.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Access {
    /// The pages before the login.
    Anyone,
    /// Every account: its own session and account.
    Account,
    Needs(Permission),
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_stored_names_are_those_of_python() {
        let names: Vec<_> = Permission::ALL.iter().map(|p| p.name()).collect();
        assert_eq!(
            names,
            [
                "view",
                "faults.acknowledge",
                "commands.send",
                "backups.manage",
                "tenant_change",
                "desired_state.edit",
                "pilot_mode.set",
                "inventory.manage",
                "rollouts.manage",
                "users.manage",
                "settings.manage",
                "maintenance.mcp",
            ]
        );
    }

    #[test]
    fn an_unknown_name_grants_nothing() {
        for name in ["", "VIEW", "view ", "everything", "users.manage.x"] {
            assert_eq!(Permission::parse(name), None, "{name:?}");
        }
    }

    #[test]
    fn only_what_was_inserted_is_held() {
        for granted in Permission::ALL {
            let mut permissions = Permissions::default();
            permissions.insert(granted);
            for asked in Permission::ALL {
                assert_eq!(
                    permissions.has(asked),
                    asked == granted,
                    "{granted:?} {asked:?}"
                );
            }
        }
        for asked in Permission::ALL {
            assert!(!Permissions::default().has(asked));
        }
    }
}
