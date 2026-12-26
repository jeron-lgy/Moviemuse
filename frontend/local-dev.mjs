// Consume the supervisor's pipe so Vite sees EOF even when the launcher window closes.
import { createServer } from 'vite'

const [, , configFile, port] = process.argv
const server = await createServer({
  configFile,
  clearScreen: false,
  server: { host: '127.0.0.1', port: Number(port), strictPort: true }
})
process.stdin.resume()
await server.listen()
server.printUrls()
