// crew.js - B.A.D. Crew roster client (rojo_bridge :8787 /api/crew + /dispatch crew.ask).
// Kept separate from rojoBridge.js because Wire-BAD-Hub.ps1 regenerates that file.
import { bridgeUrl, dispatch } from "./rojoBridge";

export async function roster() {
  const r = await fetch(bridgeUrl + "/api/crew", { headers: { Accept: "application/json" } });
  if (!r.ok) throw new Error("HTTP " + r.status);
  return r.json();
}
export const pingSeat = (seat) => dispatch("crew.ping", {}, { seat });
export const askSeat = (seat, prompt, max_tokens = 300) => dispatch("crew.ask", { prompt, max_tokens }, { seat });
