fn main() {
    std::process::exit(freefall_client_core::runner::main(
        freefall_windows::CLIENT_NAME,
        freefall_windows::real_backends,
    ));
}
