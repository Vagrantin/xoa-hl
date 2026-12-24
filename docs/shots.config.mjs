// Pictures for docs/assistant-slm.md. Run: node docs/shoot.mjs docs/shots.config.mjs
export default {
  languages: { en: 'en-GB' },
  out: 'images',
  figures: [
    { name: 'assistant-slm-overview', url: 'images/assistant-slm-overview.svg', from: 'svg', width: 1000, plain: true, load: false, scale: 2 },
    { name: 'assistant-slm-loop', url: 'images/assistant-slm-loop.svg', from: 'svg', width: 1000, plain: true, load: false, scale: 2 },
    { name: 'assistant-slm-guard', url: 'images/assistant-slm-guard.svg', from: 'svg', width: 1000, plain: true, load: false, scale: 2 },
    // Lab screenshot of the page bar, language model stopped; boxes in picture pixels.
    { name: 'assistant-models', image: 'images/assistant-models-source.en.png', imageScale: 1.5, cols: 3, notes: [
      { at: [603, 28, 343, 33], en: ['Language model', 'Red: not answering, so name the OS and packages'] },
      { at: [953, 28, 247, 33], en: ['Decision model', 'Green: ready to check that you ask for a VM'] },
      { at: [18, 82, 1451, 91], en: ['What to expect', 'Shown while a model is missing; hover a model for its role'] }] },
  ],
}
