use std::process::ExitCode;

fn main() -> ExitCode {
    let arguments: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|argument| argument.to_string_lossy().into_owned())
        .collect();
    let thermoctl_url = std::env::var("THERMOCTL_URL").ok();
    ExitCode::from(fleet_agent::cli::main(&arguments, thermoctl_url))
}
