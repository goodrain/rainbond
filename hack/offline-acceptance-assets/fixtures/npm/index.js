const marker = require('offline-fixture');
if (process.env.PORT) {
  require('http').createServer((_request, response) => response.end(marker))
    .listen(Number(process.env.PORT), '0.0.0.0');
} else {
  console.log(marker);
}
