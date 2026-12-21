import { createServer } from "node:http";

const page = `<!doctype html>
<title>Example shop</title>
<h1>Example shop</h1>
<button id="add">Add to cart</button>
<p id="count">Cart: 0</p>
<script>
  let count = 0;
  document.getElementById("add").onclick = () => {
    count += 1;
    document.getElementById("count").textContent = "Cart: " + count;
  };
</script>`;

createServer((request, response) => {
  response.setHeader("content-type", "text/html");
  response.end(page);
}).listen(Number(process.env.PORT ?? 4173), "127.0.0.1");
