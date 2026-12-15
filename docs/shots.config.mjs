// Pictures for docs/assistant-slm.md. Run: node docs/shoot.mjs docs/shots.config.mjs
export default {
  languages: { en: 'en-GB' },
  out: 'images',
  figures: [
    { name: 'assistant-slm-overview', url: 'images/assistant-slm-overview.svg', from: 'svg', width: 1000, plain: true, load: false, scale: 2 },
    { name: 'assistant-slm-loop', url: 'images/assistant-slm-loop.svg', from: 'svg', width: 1000, plain: true, load: false, scale: 2 },
    { name: 'assistant-slm-guard', url: 'images/assistant-slm-guard.svg', from: 'svg', width: 1000, plain: true, load: false, scale: 2 },
  ],
}
