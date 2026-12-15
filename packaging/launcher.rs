//! Windows entry point for the bundled, isolated CPython runtime.
#![windows_subsystem = "windows"]
use std::{
    env,
    process::{Command, ExitCode},
};
fn main() -> ExitCode {
    let Ok(path) = env::current_exe() else {
        return ExitCode::FAILURE;
    };
    let runtime = path.with_file_name("runtime");
    let result = Command::new(runtime.join("pythonw.exe"))
        .current_dir(runtime)
        .args(["-I", "-B", "-m", "seekfolio"])
        .args(env::args_os().skip(1))
        .status();
    match result {
        Ok(status) if status.success() => ExitCode::SUCCESS,
        _ => ExitCode::FAILURE,
    }
}
