import { useRef, useState } from "react";
import { Modal } from "./dialogs";
import { RefreshCw } from "lucide-react";
import { api, lock } from "./session";
import { operation, type Account, type Operation } from "./model";
import { describeVerb } from "./activity";
import { labels, type Action } from "./management";

type Receipt = {
  key: string;
  message: string;
  uncertain: boolean;
  busy?: boolean;
  record?: Operation;
  rejected?: boolean;
  checked?: boolean;
};
export const rejection: Record<number, string> = {
  400: "Invalid request. Check the action and target.",
  403: "The account cannot perform this action.",
  412: "Inventory, generation or capacity changed. Review the target and placement.",
  422: "Invalid action. Review the request fields.",
  423: "Another action is being submitted. Wait for its result.",
  424: "Could not verify inventory. Nothing was sent.",
  429: "Allocation limit reached. Check your running and stopped Cells.",
  507: "Could not record the request. Check the request journal before trying again.",
};
// A suspended tab can still run JavaScript after its session is revoked.
// Each intent owns a separate entry, so a late 401 can only discard that intent.
export function pendingRequests(principal: string) {
  const prefix = "cells-request:" + principal + ":";
  return {
    add(key: string) {
      localStorage.setItem(prefix + key, key);
    },
    remove(key: string) {
      localStorage.removeItem(prefix + key);
    },
    next(): Receipt | null {
      for (let i = 0; i < localStorage.length; i++) {
        const entry = localStorage.key(i);
        if (!entry?.startsWith(prefix)) continue;
        const key = entry.slice(prefix.length);
        if (/^[a-f0-9]{32}$/.test(key))
          return {
            key,
            message: "Check this request before submitting another action.",
            uncertain: true,
          };
      }
      return null;
    },
  };
}
export function useManagement(me: Account, refresh: () => void) {
  const requests = pendingRequests(me.principal);
  const [receipt, show] = useState<Receipt | null>(() =>
    me.role === "manager" ? requests.next() : null,
  );
  const sending = useRef(false);
  const [review, setReview] = useState(false);
  const dismiss = (key: string) => {
    requests.remove(key);
    setReview(false);
    show(requests.next());
  };
  const settle = (r: Receipt) => {
    if (!r.uncertain) requests.remove(r.key);
    show((old) => (old?.key === r.key ? r : old));
  };
  async function send(action: Action, confirm: string) {
    if (
      me.role !== "manager" ||
      sending.current ||
      receipt?.busy ||
      receipt?.uncertain
    )
      return;
    const key = crypto.randomUUID().replaceAll("-", "");
    sending.current = true;
    const pending = { key, uncertain: true };
    show({
      ...pending,
      busy: true,
      message: "Submitting " + action.verb + "…",
    });
    try {
      const previous = requests.next();
      if (previous) {
        show(previous);
        sending.current = false;
        return;
      }
      requests.add(key);
    } catch {
      show({
        key,
        message: "Could not save request ID. Nothing was sent.",
        rejected: true,
        uncertain: false,
      });
      sending.current = false;
      return;
    }
    try {
      const response = await api("actions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, confirm, request_id: key }),
      });
      if (response.ok) {
        const result = await response.json();
        if (result.request_id !== key || result.state !== "ok")
          throw new Error();
        settle({
          key,
          uncertain: false,
          message: labels[action.verb][0] + " acknowledged.",
        });
        if (
          action.verb === "delete" &&
          location.hash === "#cells/" + action.id
        ) {
          location.hash = "#cells";
        }
      } else if (response.status === 401) {
        requests.remove(key);
        lock();
      } else if (rejection[response.status]) {
        settle({
          key,
          message: rejection[response.status],
          uncertain: false,
          rejected: true,
        });
      } else if (response.status === 409) {
        show({
          ...pending,
          message:
            "Conflicting or unconfirmed request. Check status before proceeding.",
        });
      } else throw new Error();
    } catch {
      show({
        ...pending,
        message:
          "Outcome unknown. Check the operation and inventory before retrying.",
      });
    } finally {
      sending.current = false;
      refresh();
    }
  }
  async function check(r: Receipt) {
    if (sending.current || r.busy) return;
    sending.current = true;
    show({ ...r, busy: true });
    try {
      const response = await api("operations/" + r.key);
      if (response.status === 404) {
        show({
          ...r,
          busy: false,
          checked: true,
          message:
            "No controller record found. Verify the owning host and journal before clearing this request.",
        });
        return;
      }
      if (!response.ok) throw new Error();
      const record = operation.parse(await response.json());
      if (record.actor !== me.principal || record.request_id !== r.key)
        throw new Error();
      const [opName, , refused] = describeVerb(record.verb);
      settle({
        key: r.key,
        uncertain: !refused && record.state !== "ok",
        checked: true,
        record,
        message:
          opName +
          " · " +
          (refused
            ? "Refused"
            : record.state === "ok"
              ? "Completed"
              : record.state) +
          " · " +
          record.actor,
      });
    } catch {
      show({
        ...r,
        checked: false,
        busy: false,
        message:
          "Status unavailable. Check again when the controller is reachable.",
      });
    } finally {
      sending.current = false;
      refresh();
    }
  }
  const feedback = receipt && (
    <div
      className={
        "receipt " +
        (receipt.busy
          ? "waiting"
          : receipt.uncertain || receipt.rejected
            ? "warning"
            : "success")
      }
      role={receipt.uncertain && !receipt.busy ? "alert" : "status"}
    >
      <div>
        <strong>{receipt.message}</strong>
        <span className="mono">{receipt.key}</span>
        {receipt.record && (
          <span>
            {[
              receipt.record.host,
              receipt.record.id,
              new Date(receipt.record.started_at * 1000).toLocaleString(),
            ]
              .filter(Boolean)
              .join(" · ")}
          </span>
        )}
      </div>
      {review && (
        <Modal kind="reconcile" close={() => setReview(false)}>
          <h2>Clear this request?</h2>
          <code>{receipt.key}</code>
          <p>
            Verify the outcome against the owning host and controller first.
            Clearing the reminder leaves the operation and journal intact.
          </p>
          <div className="inline confirm-buttons">
            <button onClick={() => setReview(false)}>Keep reminder</button>
            <button className="primary" onClick={() => dismiss(receipt.key)}>
              Outcome verified
            </button>
          </div>
        </Modal>
      )}
      {!receipt.busy && (
        <>
          {!receipt.rejected && (
            <button onClick={() => check(receipt)}>
              <RefreshCw />
              Check status
            </button>
          )}
          {(!receipt.uncertain || receipt.checked) && (
            <button
              className="secondary"
              onClick={() =>
                receipt.uncertain ? setReview(true) : dismiss(receipt.key)
              }
            >
              {receipt.uncertain ? "I reconciled this request" : "Dismiss"}
            </button>
          )}
        </>
      )}
    </div>
  );
  const clearSettled = () => {
    show((current) =>
      current && !current.uncertain && !current.busy ? null : current,
    );
  };
  return {
    send,
    feedback,
    clearSettled,
    blocked: !!receipt?.uncertain || !!receipt?.busy,
  };
}
