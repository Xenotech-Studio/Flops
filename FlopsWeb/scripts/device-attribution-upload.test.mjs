import test from 'node:test'
import assert from 'node:assert/strict'
import { uploadFileForChatApi, uploadFileToURL } from '../src/apis/file_to_url.js'

test('actual XHR upload entries use current beacon identity only for own API', async () => {
  const entries = new Map([['beaconDeviceId', 'web_A']])
  globalThis.localStorage = { getItem: (key) => entries.get(key), setItem: (key, value) => entries.set(key, value) }
  globalThis.location = { href: 'https://flops.xenotech.studio/' }
  const sent = []
  class XHR {
    headers = new Headers()
    listeners = {}
    upload = { addEventListener() {} }
    status = 200
    responseText = '{"url":"https://files.test/fixture"}'
    open(method, url) { this.method = method; this.url = url }
    setRequestHeader(name, value) { this.headers.set(name, value) }
    addEventListener(name, callback) { this.listeners[name] = callback }
    send(body) { sent.push(this); this.body = body; this.listeners.load?.() }
  }
  globalThis.XMLHttpRequest = XHR
  const file = new File(['fixture'], 'fixture.txt')
  await uploadFileForChatApi(file, { headers: { Authorization: 'fixture', 'X-Flops-Device-Id': 'stale' } })
  assert.equal(sent[0].headers.get('X-Flops-Device-Id'), 'web_A')
  assert.equal(sent[0].headers.get('Authorization'), 'fixture')
  entries.set('beaconDeviceId', 'web_B')
  await new Promise((resolve, reject) => uploadFileToURL(file, '', (error) => error ? reject(error) : resolve()))
  assert.equal(sent[1].headers.get('X-Flops-Device-Id'), 'web_B')
  await uploadFileForChatApi(file, { baseUrl: 'https://third.test', headers: { 'X-Flops-Device-Id': 'stale' } })
  assert.equal(sent[2].headers.has('X-Flops-Device-Id'), false)
});
