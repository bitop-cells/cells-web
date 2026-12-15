import { z } from "zod";
import { portalRequest, type AccessCommand } from "../session";
import { workspace } from "./workspace";

const at = workspace.shape.observed_at;
const worker = workspace.shape.agents.element.shape;
const offer = z.strictObject({
  access_id: z.string().regex(/^[0-9a-f]{32}$/),
  agent: worker.name.refine((name) => name !== "operator"),
  cell_id: worker.cells.element.shape.id,
  generation: z.int().positive(),
  access: z.enum(["terminal", "files"]),
  attached: z.boolean(),
  expires_at: at,
});
export type Offer = z.infer<typeof offer>;

function current(o: Offer, now: number) {
  return o.expires_at > now && o.expires_at <= now + 120;
}
export const listing = z
  .strictObject({
    observed_at: at,
    offers: z.array(offer).max(8),
  })
  .refine(
    ({ observed_at, offers }) =>
      new Set(offers.map((o) => o.cell_id)).size === offers.length &&
      offers.every(
        (o, i) =>
          current(o, observed_at) &&
          (!i || o.access_id > offers[i - 1].access_id),
      ),
  );
const reply = z.strictObject({ observed_at: at, offer, result: z.unknown() });

export function sameGrant(a: Offer, b: Offer) {
  return (
    a.access_id === b.access_id &&
    a.agent === b.agent &&
    a.cell_id === b.cell_id &&
    a.access === b.access &&
    a.generation === b.generation &&
    a.expires_at === b.expires_at
  );
}

const counter = z.int().nonnegative();
const frame = z.strictObject({
  cursor: counter,
  next_cursor: counter,
  sequence: counter,
  done: z.boolean(),
  data: z.string().max(21848),
});
export function readFrame(raw: unknown) {
  const r = frame.parse(raw);
  const decoded = atob(r.data);
  if (
    decoded.length > 16384 ||
    btoa(decoded) !== r.data ||
    r.cursor + decoded.length !== r.next_cursor ||
    (r.done && decoded.length)
  )
    throw Error();
  return {
    sequence: r.sequence,
    cursor: r.cursor,
    next: r.next_cursor,
    done: r.done,
    bytes: Uint8Array.from(decoded, (s) => s.charCodeAt(0)),
  };
}
export type Frame = ReturnType<typeof readFrame>;
export function ack(raw: unknown, expected: number) {
  const { sequence } = z.strictObject({ sequence: counter }).parse(raw);
  if (sequence !== expected) throw Error();
  return sequence;
}

export const size = { rows: 24, cols: 80 };

// One operation at a time, including when changing tabs in the panel.
// A failed acknowledgement makes all pending work ineligible. Only a new
// user action may resume, with a fresh attachment and the guest's cursor.
export class Channel {
  private readonly attachment = Array.from(
    crypto.getRandomValues(new Uint8Array(16)),
    (b) => b.toString(16).padStart(2, "0"),
  ).join("");
  private readonly controller = new AbortController();
  private tail = Promise.resolve();
  private closing = false;
  constructor(
    readonly item: Offer,
    private csrf: string,
    private offset: number,
    private onFailure: (auth: boolean) => void,
  ) {}

  abort() {
    this.controller.abort();
  }

  fail(auth = false) {
    if (!this.controller.signal.aborted) {
      this.abort();
      this.onFailure(auth);
    }
  }
  private async request(command: AccessCommand) {
    const { signal } = this.controller;
    signal.throwIfAborted();
    if (this.closing && command.action !== "close") throw Error();
    const started = performance.now();
    const end = this.item.expires_at * 1000;
    if (started + this.offset >= end) throw Error();
    const response = await portalRequest(
      {
        csrf: this.csrf,
        workspace: true,
        access: {
          ...command,
          access_id: this.item.access_id,
          attachment: this.attachment,
        },
      },
      signal,
    );
    if (response.status === 401 || response.status === 403) this.fail(true);
    if (response.status !== 200) throw Error();
    const sample = reply.parse(await response.json());
    signal.throwIfAborted();
    const observed = sample.observed_at * 1000;
    if (
      !sameGrant(this.item, sample.offer) ||
      !sample.offer.attached ||
      !current(sample.offer, sample.observed_at) ||
      observed < started + this.offset - 5500 ||
      observed > performance.now() + this.offset + 5500
    )
      throw Error();
    this.offset = Math.max(this.offset, observed - started);
    if (performance.now() + this.offset >= end) throw Error();
    return sample.result;
  }

  send(command: AccessCommand): Promise<unknown> {
    if (this.closing) return Promise.reject(Error());
    if (command.action === "close") this.closing = true;
    const result = this.tail.then(() => this.request(command));
    this.tail = result.then(
      () => {},
      () => {
        if (!this.closing || command.action === "close") this.fail();
      },
    );
    return result;
  }

  async open() {
    if (this.item.access === "files") {
      z.strictObject({}).parse(
        await this.send({
          action: this.item.attached ? "resume" : "connect_files",
        }),
      );
    } else if (this.item.attached) {
      return readFrame(await this.send({ action: "resume" }));
    } else {
      ack(await this.send({ action: "connect_terminal", ...size }), 0);
    }
  }

  async close() {
    z.strictObject({ closed: z.literal(true) }).parse(
      await this.send({ action: "close" }),
    );
  }
}
