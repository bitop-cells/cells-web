// Added only to a disposable copy by prepare_terminal.py. The supervisor
// uses the real managed store and dispatch. A Unix listener substitutes
// for Firecracker's CONNECT and passes each request to the guest codec.
pub fn fixture() -> Result<()> {
    use std::os::unix::net::UnixListener;
    let var = |name| std::env::var(name).map_err(|_| invalid());
    if var("CELLS_DISPOSABLE_PTY_TEST")? != "1"
        || Path::new("/dev/vdb").exists()
        || rustix::process::getuid().as_raw() != 65534
    {
        return Err(invalid());
    }
    let id = var("TEST_ID")?;
    let generation = var("TEST_GENERATION")?
        .parse::<u64>()
        .map_err(|_| invalid())?;
    let expires_at = var("TEST_EXPIRY")?.parse::<u64>().map_err(|_| invalid())?;
    let network = var("TEST_NETWORK")?;
    if !id.starts_with("c-")
        || id.len() != 34
        || !id[2..].bytes().all(|b| b.is_ascii_hexdigit())
        || !matches!(network.as_str(), "none" | "project")
    {
        return Err(invalid());
    }
    let spec = cells_core::compute::Launch::parse(
        &var("TEST_NAME")?,
        &["--image", "ubuntu", "--network", &network],
    )
    .map_err(|_| invalid())?;
    let base = Path::new("/tmp/terminal-store");
    fs::create_dir(base)?;
    let dir = base.join(&id);
    fs::create_dir(&dir)?;
    fs::write(dir.join("id"), id.as_bytes())?;
    fs::write(
        dir.join("record.json"),
        serde_json::to_vec(&json!({
            "id":id, "spec":spec, "generation":generation, "expires_at":expires_at
        }))?,
    )?;
    let listener = UnixListener::bind(dir.join("vsock"))?;
    configure_listener(&listener)?;
    let mut input = File::from(rustix::io::dup(io::stdin())?);
    set_nonblocking(&input)?;
    let mut output = io::stdout().lock();
    let mut session = None;
    loop {
        if !wait_for_request(&input, &mut session)? {
            continue;
        }
        let packet = read_frame(&mut input, Instant::now() + EXCHANGE_TIMEOUT)?;
        let args: Vec<String> = serde_json::from_slice(&packet)?;
        let args: Vec<_> = args.iter().map(String::as_str).collect();
        if !matches!(args.as_slice(), ["tty", _, op, ..] if op.starts_with("agent-"))
            || args[1] != format!("{id}@{generation}")
            || packet.len() > 8192
        {
            return Err(invalid());
        }
        let result = thread::scope(|scope| -> Result<Value> {
            let worker = scope.spawn(|| cells_runtime::managed::dispatch(base, &args));
            let mut ready = [PollFd::new(&listener, PollFlags::IN)];
            let timeout = Timespec::try_from(EXCHANGE_TIMEOUT).map_err(|_| invalid())?;
            if poll(&mut ready, Some(&timeout))? != 1 {
                return Err(invalid());
            }
            let Some((mut peer, _)) = accept_once(&listener, &mut session, UnixListener::accept)?
            else {
                return Err(invalid());
            };
            peer.set_read_timeout(Some(EXCHANGE_TIMEOUT))?;
            peer.set_write_timeout(Some(EXCHANGE_TIMEOUT))?;
            let mut hello = [0; 13];
            peer.read_exact(&mut hello)?;
            if &hello != b"CONNECT 8000\n" {
                return Err(invalid());
            }
            peer.write_all(b"OK 1\n")?;
            exchange_with(peer, &mut session, EXCHANGE_TIMEOUT, EXCHANGE_TIMEOUT)?;
            Ok(worker
                .join()
                .map_err(|_| invalid())?
                .unwrap_or_else(|_| json!({"error":"guest refusal"})))
        })?;
        write_frame(&mut output, &result)?;
        output.flush()?;
    }
}
