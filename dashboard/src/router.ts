export type Route =
  | { name: "runs" }
  | { name: "run"; id: string }
  | { name: "questions" }
  | { name: "budget" }
  | { name: "decisions" }
  | { name: "notfound" };

export function matchRoute(pathname: string): Route {
  const path = pathname.length > 1 ? pathname.replace(/\/+$/, "") : pathname;
  if (path === "/" || path === "/index.html") return { name: "runs" };
  if (path === "/questions") return { name: "questions" };
  if (path === "/budget") return { name: "budget" };
  if (path === "/decisions") return { name: "decisions" };
  const run = /^\/runs\/([^/]+)$/.exec(path);
  if (run?.[1] !== undefined) {
    try {
      return { name: "run", id: decodeURIComponent(run[1]) };
    } catch {
      return { name: "notfound" };
    }
  }
  return { name: "notfound" };
}

export function tabFor(route: Route): "runs" | "questions" | "budget" | "decisions" | null {
  switch (route.name) {
    case "runs":
    case "run":
      return "runs";
    case "questions":
    case "budget":
    case "decisions":
      return route.name;
    case "notfound":
      return null;
  }
}

export function runPath(id: string): string {
  return `/runs/${encodeURIComponent(id)}`;
}
