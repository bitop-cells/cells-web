export const linkedTask = () =>
  /^#task\/([a-f0-9]{32})$/.exec(location.hash)?.[1];

// Only carry the requested task reference across the OIDC redirect. The
// API still authorizes it using the newly authenticated session.
const returnKey = "cells-return-task";
export function rememberLink() {
  try {
    const task = linkedTask();
    if (task) sessionStorage.setItem(returnKey, task + "." + Date.now());
    else sessionStorage.removeItem(returnKey);
  } catch {
    /* Private browsing may disable storage. */
  }
}
export function restoreLink() {
  try {
    const target = sessionStorage.getItem(returnKey);
    sessionStorage.removeItem(returnKey);
    if (!target || location.hash) return;
    const [task, at] = target.split(".");
    if (/^[a-f0-9]{32}$/.test(task) && Date.now() - Number(at) < 300000)
      history.replaceState(null, "", "/work#task/" + task);
  } catch {
    /* The list is available even without a return link. */
  }
}
