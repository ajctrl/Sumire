const {spawn} = require('node:child_process');
const script = process.env.SUMIRE_ACTIONS_REVIEW === 'true' ? 'upstream-actions' : 'sync-upstream';
const child = spawn('python3', [`.github/scripts/${script}.py`], {
  stdio: 'inherit', env: process.env
});
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => child.kill(signal));
}
child.on('error', () => { process.exitCode = 1; });
child.on('exit', code => { process.exitCode = code === null ? 1 : code; });
