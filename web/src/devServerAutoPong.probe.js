/**
 * Runs outside Jest's VM. The dev server listens on the unspecified address
 * and accepts a WebSocket from a non-loopback peer. That peer sends Ping
 * frames, answers the server heartbeat with Pong frames, and does not read.
 * Exits 0 when the server keeps the userland write buffer under 32 KiB
 * (ws 8.23.0 bounds pending automatic pongs). Exits 1 on ws 8.21.3, which
 * keeps the socket open and queues those pongs with no pending bound.
 */
const crypto = require('crypto');
const net = require('net');
const os = require('os');
const webpack = require('webpack');
const WebpackDevServer = require('webpack-dev-server');
const createConfig = require('../webpack.config.js');

const OPEN = 1;
const BUFFER_CEILING = 32 * 1024;
const OPCODE_PING = 0x09;
const OPCODE_PONG = 0x0a;

function externalIPv4() {
  for (const entries of Object.values(os.networkInterfaces())) {
    for (const entry of entries || []) {
      if (entry.family === 'IPv4' && !entry.internal) return entry.address;
    }
  }
  return undefined;
}

function maskedFrame(opcode, payload) {
  const mask = crypto.randomBytes(4);
  const frame = Buffer.allocUnsafe(6 + payload.length);
  frame[0] = 0x80 | opcode;
  frame[1] = 0x80 | payload.length;
  mask.copy(frame, 2);
  for (let i = 0; i < payload.length; i += 1) {
    frame[6 + i] = payload[i] ^ mask[i & 3];
  }
  return frame;
}

function readHandshake(socket) {
  return new Promise((resolve, reject) => {
    let buf = Buffer.alloc(0);
    const onData = (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      const end = buf.indexOf('\r\n\r\n');
      if (end === -1) return;
      socket.removeListener('data', onData);
      const rest = buf.subarray(end + 4);
      if (rest.length > 0) socket.unshift(rest);
      socket.pause();
      resolve(buf.subarray(0, end).toString('latin1'));
    };
    socket.on('data', onData);
    socket.on('error', reject);
  });
}

async function openPeer(ip, port) {
  const socket = new net.Socket();
  socket.setNoDelay(true);
  socket.connect(port, ip);
  await new Promise((resolve, reject) => {
    socket.once('connect', resolve);
    socket.once('error', reject);
  });
  const key = crypto.randomBytes(16).toString('base64');
  socket.write(
    [
      'GET /ws HTTP/1.1',
      `Host: ${ip}:${port}`,
      `Origin: http://${ip}:${port}`,
      'Upgrade: websocket',
      'Connection: Upgrade',
      `Sec-WebSocket-Key: ${key}`,
      'Sec-WebSocket-Version: 13',
      '',
      '',
    ].join('\r\n'),
  );
  const head = await readHandshake(socket);
  if (!head.startsWith('HTTP/1.1 101')) {
    socket.destroy();
    throw new Error(`dev server rejected the network peer: ${head}`);
  }
  return socket;
}

async function main() {
  const config = createConfig(undefined, { mode: 'development' });
  if (!config.devServer || config.devServer.port !== 3001 || config.devServer.host !== undefined) {
    throw new Error('devServer must listen on port 3001 with the default host');
  }
  config.infrastructureLogging = { level: 'error' };
  config.stats = 'errors-only';
  const compiler = webpack(config);
  const server = new WebpackDevServer({ ...config.devServer, port: 0 }, compiler);
  let socket;
  try {
    await server.start();
    const address = server.server.address();
    if (!address || typeof address === 'string' || !['::', '0.0.0.0'].includes(address.address)) {
      throw new Error(`dev server is not reachable on an unspecified address: ${JSON.stringify(address)}`);
    }
    const ip = externalIPv4() || '127.0.0.1';
    socket = await openPeer(ip, address.port);
    const accepted = server.webSocketServer.clients.find(
      (client) => client._socket && client._socket.remotePort === socket.localPort,
    );
    if (!accepted || accepted.readyState !== OPEN) {
      throw new Error('dev server did not accept the peer');
    }
    if (!String(accepted._socket.remoteAddress).includes(ip)) {
      throw new Error(`peer was not accepted on ${ip} (got ${accepted._socket.remoteAddress})`);
    }

    const payload = Buffer.alloc(125, 0x61);
    const pingFrame = maskedFrame(OPCODE_PING, payload);
    const pongFrame = maskedFrame(OPCODE_PONG, payload);
    let maxBuffered = 0;
    let pings = 0;
    for (; pings < 80000; pings += 1) {
      if (accepted.readyState !== OPEN) break;
      socket.write(pingFrame);
      if (pings % 40 === 0) socket.write(pongFrame);
      if (pings % 100 === 0) {
        await new Promise((resolve) => setImmediate(resolve));
        if (accepted.bufferedAmount > maxBuffered) maxBuffered = accepted.bufferedAmount;
        if (maxBuffered > BUFFER_CEILING) break;
      }
    }

    const result = {
      pings,
      maxBuffered,
      readyState: accepted.readyState,
      ceiling: BUFFER_CEILING,
      peer: ip,
      listen: address.address,
    };
    console.log(JSON.stringify(result));
    if (pings <= 100 || maxBuffered >= BUFFER_CEILING || accepted.readyState === OPEN) {
      throw new Error(
        `automatic pong buffer grew without a bound: ${maxBuffered} bytes after ${pings} pings (readyState ${accepted.readyState})`,
      );
    }
  } finally {
    if (socket) socket.destroy();
    await server.stop();
  }
}

main()
  .then(() => process.exit(0))
  .catch((err) => {
    console.error(err && err.stack ? err.stack : err);
    process.exit(1);
  });
