import type { Api } from "./api/client.ts";
import type { Session, Timers } from "./auth/session.ts";
import type { Visibility } from "./poll.ts";

export interface Ctx {
  api: Api;
  session: Session;
  navigate: (path: string) => void;
  visibility: Visibility;
  timers: Timers;
  now: () => number;
  email: string;
  /** The API this dashboard talks to, which keeps what it saves apart from another API's. */
  apiUrl: string;
  /** Tells the tab bar how many questions wait, or null when that is not known. */
  reportWaiting: (count: number | null) => void;
}
