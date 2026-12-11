import { describe, it, expect } from 'vitest'

import { ImageDecodeError, ImageTooLargeError, MAX_SIDE, shrunkName, targetSize } from './shrinkImage'

describe('targetSize', () => {
  it('scales a landscape image so the longest side is the limit', () => {
    expect(targetSize(3840, 2160)).toEqual({ width: MAX_SIDE, height: 1080 })
  })

  it('scales a portrait image by its height', () => {
    expect(targetSize(1000, 4000)).toEqual({ width: 480, height: 1920 })
  })

  it('never enlarges a small image', () => {
    expect(targetSize(1280, 720)).toEqual({ width: 1280, height: 720 })
    expect(targetSize(1920, 1080)).toEqual({ width: 1920, height: 1080 })
  })

  it('rounds and keeps at least one pixel per side', () => {
    expect(targetSize(2561, 1441, 1280)).toEqual({ width: 1280, height: 720 })
    expect(targetSize(10000, 1, 1920)).toEqual({ width: 1920, height: 1 })
  })
})

describe('shrunkName', () => {
  it('swaps the extension for the encoded type', () => {
    expect(shrunkName('kill.png', 'image/webp')).toBe('kill.webp')
    expect(shrunkName('kill.png', 'image/jpeg')).toBe('kill.jpg')
  })

  it('keeps dots inside the stem and handles no extension', () => {
    expect(shrunkName('raid.night.2.PNG', 'image/webp')).toBe('raid.night.2.webp')
    expect(shrunkName('capture', 'image/jpeg')).toBe('capture.jpg')
  })

  it('falls back to a generic stem for a dotfile-style name', () => {
    expect(shrunkName('.png', 'image/webp')).toBe('.png.webp')
    expect(shrunkName('', 'image/webp')).toBe('screenshot.webp')
  })
})

describe('errors', () => {
  it('carry the user-facing message', () => {
    expect(new ImageDecodeError('a.bmp').message).toBe('a.bmp is not an image the browser can read.')
    expect(new ImageTooLargeError('a.png').message).toBe('a.png is too large even after shrinking.')
  })
})
