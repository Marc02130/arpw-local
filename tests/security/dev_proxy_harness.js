/**
 * Starts the repository webpack dev server.
 *
 * The listen host and proxy options come from web/webpack.config.js. The
 * harness only replaces the proxy target with the API under test and asks
 * the OS for an ephemeral port. It prints one LISTEN line when the server
 * is accepting connections, then stays up until SIGTERM.
 */
const fs = require('fs');
const path = require('path');

const webRoot = path.resolve(__dirname, '../../web');
process.chdir(webRoot);

const webpack = require(path.join(webRoot, 'node_modules/webpack'));
const WebpackDevServer = require(path.join(webRoot, 'node_modules/webpack-dev-server'));
const createConfig = require(path.join(webRoot, 'webpack.config.js'));

function writeLine(payload) {
  fs.writeSync(1, `${payload}\n`);
}

async function main() {
  const apiOrigin = process.env.API_ORIGIN;
  if (!apiOrigin) throw new Error('API_ORIGIN is required');

  const config = createConfig(undefined, { mode: 'development' });
  const devServer = { ...config.devServer, port: 0 };
  if (!Array.isArray(devServer.proxy) || devServer.proxy.length === 0) {
    throw new Error('devServer.proxy is missing');
  }
  devServer.proxy = devServer.proxy.map((entry) => ({ ...entry, target: apiOrigin }));
  config.infrastructureLogging = { level: 'error' };
  config.stats = 'errors-only';
  config.plugins = (config.plugins || []).filter(
    (plugin) => plugin.constructor.name !== 'ForkTsCheckerWebpackPlugin',
  );

  const compiler = webpack(config);
  const server = new WebpackDevServer(devServer, compiler);
  await server.start();
  const address = server.server.address();
  writeLine(
    `LISTEN ${JSON.stringify({
      address: address && address.address,
      port: address && address.port,
      family: address && address.family,
      configuredHost: Object.prototype.hasOwnProperty.call(config.devServer, 'host')
        ? config.devServer.host
        : null,
      xfwd: devServer.proxy.map((entry) => entry.xfwd === true),
    })}`,
  );

  await new Promise((resolve) => {
    const stop = () => {
      server
        .stop()
        .catch(() => {})
        .finally(() => resolve());
    };
    process.on('SIGTERM', stop);
    process.on('SIGINT', stop);
  });
}

main().catch((err) => {
  fs.writeSync(2, `${err && err.stack ? err.stack : err}\n`);
  process.exit(1);
});
