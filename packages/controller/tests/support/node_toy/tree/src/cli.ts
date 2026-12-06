import { shout } from "./lib.ts";

for (const word of process.argv.slice(2)) {
  console.log(shout(word));
}
