/**
 * @jest-environment node
 *
 * The flood runs in a child process because webpack's dev server uses dynamic
 * import, which Jest's VM rejects. The child exits 0 only when a non-reading
 * network peer cannot grow the dev server's automatic-pong write buffer.
 * On ws 8.21.3 the child exits 1.
 */
import { spawnSync } from 'child_process';
import path from 'path';

describe('webpack dev server automatic pong buffering', () => {
  jest.setTimeout(60_000);

  it('keeps a non-reading network peer from growing the pong write buffer', () => {
    const env = { ...process.env };
    delete env.NODE_OPTIONS;
    const result = spawnSync(process.execPath, [path.join(__dirname, 'devServerAutoPong.probe.js')], {
      cwd: path.join(__dirname, '..'),
      encoding: 'utf8',
      env,
      timeout: 55_000,
    });
    if (result.status !== 0) {
      throw new Error(
        `dev server did not bound automatic pongs (exit ${result.status})\n${result.stdout || ''}${result.stderr || ''}`,
      );
    }
    expect(result.status).toBe(0);
  });
});
