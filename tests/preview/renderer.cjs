// Fixture-only renderer. No browser debugging port, server, downloaded
// dependencies or host mounts. Document bytes arrive on stdin only.
const fs = require("node:fs");
const { spawn } = require("node:child_process");
const { crc32, inflateSync } = require("node:zlib");
const check = (v) => {
  if (!v) throw Error("invalid snapshot");
};
const fail = () => process.exit(1);
process.on("uncaughtException", fail);
process.on("unhandledRejection", fail);

const shell =
  "/ms-playwright/chromium_headless_shell-1223/chrome-linux/headless_shell";
const url = "https://preview.invalid/";
const header = (name, value) => ({ name, value });
const headers = [
  header("Content-Type", "text/html; charset=utf-8"),
  header("Cache-Control", "no-store"),
  header("Referrer-Policy", "no-referrer"),
  header("X-DNS-Prefetch-Control", "off"),
  header(
    "Content-Security-Policy",
    "sandbox; default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
  ),
];

function verifyContainer() {
  check(
    process.getuid() === 65534 &&
      process.getgid() === 65534 &&
      fs.existsSync("/.dockerenv"),
  );
  const status = fs.readFileSync("/proc/self/status", "utf8");
  for (const cap of ["Inh", "Prm", "Eff", "Bnd", "Amb"]) {
    check(new RegExp("^Cap" + cap + ":\\s+0+$", "m").test(status));
  }
  check(/^NoNewPrivs:\s+1$/m.test(status) && /^Seccomp:\s+2$/m.test(status));
  // The Desktop kernel also exposes dormant tunnel devices.
  check(
    fs
      .readdirSync("/sys/class/net")
      .filter((n) => n !== "bonding_masters" && n !== "lo")
      .every(
        (n) =>
          (Number(fs.readFileSync("/sys/class/net/" + n + "/flags", "utf8")) &
            1) ===
          0,
      ),
  );
  check(
    fs.readFileSync("/proc/net/route", "utf8").trim().split("\n").length === 1,
  );
  check(
    !fs.existsSync("/proc/net/if_inet6") ||
      fs
        .readFileSync("/proc/net/if_inet6", "utf8")
        .split("\n")
        .every((line) => line === "" || line.endsWith(" lo")),
  );
  check(
    fs
      .readFileSync("/proc/self/mountinfo", "utf8")
      .split("\n")
      .some(
        (line) =>
          line.split(" ")[4] === "/" &&
          line.split(" ")[5].split(",").includes("ro"),
      ),
  );
}

// Consume Chromium's PNG *inside* the disposable container. Return only the
// fixed-size RGB scanlines with their filter bytes. The bridge constructs a
// new PNG and never parses compressed browser output or copies its metadata.
function pixels(image) {
  const magic = Buffer.from("89504e470d0a1a0a", "hex");
  check(image.length <= 300000 && image.subarray(0, 8).equals(magic));
  const parts = [];
  let ended = false;
  let offset = 8;
  while (offset < image.length) {
    const length = image.readUInt32BE(offset);
    const end = offset + 12 + length;
    check(
      end <= image.length &&
        crc32(image.subarray(offset + 4, end - 4)) ===
          image.readUInt32BE(end - 4),
    );
    const tag = image.toString("latin1", offset + 4, offset + 8);
    if (offset === 8) {
      check(
        tag === "IHDR" &&
          image.toString("hex", offset + 8, end - 4) ===
            "000003c00000021c0802000000",
      );
    } else if (tag === "IEND") {
      check(end === image.length && length === 0 && parts.length > 0);
      ended = true;
    } else if (tag === "IDAT") {
      parts.push(image.subarray(offset + 8, end - 4));
    } else {
      check(/^[a-z]/.test(tag));
    }
    offset = end;
  }
  check(ended);
  const stride = 960 * 3 + 1;
  const size = stride * 540;
  const compressed = Buffer.concat(parts);
  const { buffer, engine } = inflateSync(compressed, {
    info: true,
    maxOutputLength: size,
  });
  check(engine.bytesWritten === compressed.length && buffer.length === size);
  for (let i = 0; i < size; i += stride) check(buffer[i] <= 4);
  return buffer;
}

async function snapshot(body) {
  // Docker's restricted seccomp profile prevents nested user namespaces.
  // The disposable, unprivileged, offline container is the isolation boundary.
  const child = spawn(
    shell,
    [
      "--no-sandbox",
      "--remote-debugging-pipe",
      "--disable-background-networking",
      "--disable-sync",
      "--disable-extensions",
      "--disable-gpu",
      "--disable-quic",
      "--disable-breakpad",
      "--disable-dev-shm-usage",
      "--disable-component-update",
      "--host-resolver-rules=MAP * ~NOTFOUND",
      "--user-data-dir=/tmp/chrome",
    ],
    {
      env: { HOME: "/tmp", LANG: "C.UTF-8", PATH: "/usr/bin:/bin" },
      stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"],
    },
  );
  child.on("error", fail);
  child.on("exit", fail);
  let id = 0,
    sessionId,
    message = "",
    served = false;
  const pending = new Map();
  const send = (method, params = {}) =>
    new Promise((resolve) => {
      pending.set(++id, resolve);
      child.stdio[3].write(
        JSON.stringify({ id, sessionId, method, params }) + "\0",
      );
    });
  let loaded;
  const ready = new Promise((resolve) => {
    loaded = resolve;
  });
  child.stdio[4].setEncoding("utf8").on("data", (part) => {
    message += part;
    check(message.length <= 2097152);
    const frames = message.split("\0");
    message = frames.pop();
    for (const frame of frames) {
      const reply = JSON.parse(frame);
      if (reply.id) {
        check(!reply.error && pending.has(reply.id));
        pending.get(reply.id)(reply.result);
        pending.delete(reply.id);
      } else if (
        reply.sessionId === sessionId &&
        reply.method === "Fetch.requestPaused"
      ) {
        const { requestId, request, resourceType } = reply.params;
        if (
          !served &&
          resourceType === "Document" &&
          request.url === url &&
          request.method === "GET"
        ) {
          served = true;
          send("Fetch.fulfillRequest", {
            requestId,
            responseCode: 200,
            responseHeaders: headers,
            body,
          });
        } else {
          send("Fetch.failRequest", {
            requestId,
            errorReason: "BlockedByClient",
          });
        }
      } else if (
        served &&
        reply.sessionId === sessionId &&
        reply.method === "Page.loadEventFired"
      )
        loaded();
    }
  });
  const { targetId } = await send("Target.createTarget", {
    url: "about:blank",
  });
  ({ sessionId } = await send("Target.attachToTarget", {
    targetId,
    flatten: true,
  }));
  await send("Page.enable");
  await send("Emulation.setScriptExecutionDisabled", { value: true });
  await send("Emulation.setDeviceMetricsOverride", {
    width: 960,
    height: 540,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await send("Network.setBypassServiceWorker", { bypass: true });
  await send("Fetch.enable", { patterns: [{ urlPattern: "*" }] });
  const nav = await send("Page.navigate", { url });
  check(!nav.errorText);
  await ready;
  const { data } = await send("Page.captureScreenshot", {
    format: "png",
    fromSurface: true,
  });
  const result = pixels(Buffer.from(data, "base64"));
  process.stdout.write(result, () => process.exit(0));
}

verifyContainer();
const content = fs.readFileSync(0);
check(content.length > 0 && content.length <= 32768);
snapshot(content.toString("base64"));
