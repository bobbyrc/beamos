// Stops the relay when the program that started it goes away, however it ended. Windows has no SIGTERM to send.
process.stdin.on('end', () => process.emit('SIGTERM')).on('error', () => process.emit('SIGTERM')).resume();
