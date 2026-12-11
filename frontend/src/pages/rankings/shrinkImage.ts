/**
 * shrinkImage — shrink a chosen screenshot in the browser before it is
 * uploaded with a kill submission.
 *
 * The server takes at most 3,000,000 bytes per screenshot (and caps a whole
 * request at 12 MiB), while a normal full-HD PNG is larger than that. Each
 * image is decoded (createImageBitmap, falling back to an <img> element),
 * drawn to a canvas whose longest side is at most 1920 px, and exported as
 * WebP at quality 0.85, or JPEG 0.85 when the browser cannot encode WebP.
 * A result still over the limit is retried at quality 0.7; after that the
 * image is refused with ImageTooLargeError. An image the browser cannot
 * decode raises ImageDecodeError.
 *
 * targetSize and shrunkName are pure and unit-tested; the canvas path is
 * mocked in the modal tests because jsdom has no canvas.
 */

export const MAX_UPLOAD_BYTES = 3_000_000
export const MAX_SIDE = 1920
const QUALITIES = [0.85, 0.7]

export class ImageDecodeError extends Error {
  constructor(name: string) {
    super(`${name} is not an image the browser can read.`)
    this.name = 'ImageDecodeError'
  }
}

export class ImageTooLargeError extends Error {
  constructor(name: string) {
    super(`${name} is too large even after shrinking.`)
    this.name = 'ImageTooLargeError'
  }
}

/** Canvas size for an image: longest side at most `maxSide`, never enlarged. */
export function targetSize(width: number, height: number, maxSide = MAX_SIDE): { width: number; height: number } {
  const scale = Math.min(1, maxSide / Math.max(width, height, 1))
  return {
    width: Math.max(1, Math.round(width * scale)),
    height: Math.max(1, Math.round(height * scale)),
  }
}

/** Upload name: the original stem with the extension of the encoded type. */
export function shrunkName(name: string, type: string): string {
  const dot = name.lastIndexOf('.')
  const stem = (dot > 0 ? name.slice(0, dot) : name) || 'screenshot'
  return `${stem}${type === 'image/webp' ? '.webp' : '.jpg'}`
}

interface Decoded { source: CanvasImageSource; width: number; height: number; release: () => void }

async function decode(file: File): Promise<Decoded> {
  if (typeof createImageBitmap === 'function') {
    try {
      const bmp = await createImageBitmap(file)
      return { source: bmp, width: bmp.width, height: bmp.height, release: () => bmp.close() }
    } catch {
      // Fall through to the <img> path, which some browsers decode more formats with.
    }
  }
  const url = URL.createObjectURL(file)
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image()
      el.onload = () => resolve(el)
      el.onerror = () => reject(new Error('decode failed'))
      el.src = url
    })
    if (!img.naturalWidth || !img.naturalHeight) throw new Error('empty image')
    return { source: img, width: img.naturalWidth, height: img.naturalHeight, release: () => URL.revokeObjectURL(url) }
  } catch {
    URL.revokeObjectURL(url)
    throw new ImageDecodeError(file.name)
  }
}

function toBlob(canvas: HTMLCanvasElement, type: string, quality: number): Promise<Blob | null> {
  return new Promise(resolve => canvas.toBlob(resolve, type, quality))
}

/** WebP at `quality`, or JPEG at the same quality when WebP is not available. */
async function encode(canvas: HTMLCanvasElement, quality: number): Promise<Blob> {
  const webp = await toBlob(canvas, 'image/webp', quality)
  if (webp && webp.type === 'image/webp') return webp
  const jpeg = await toBlob(canvas, 'image/jpeg', quality)
  if (!jpeg) throw new Error('The browser could not encode the image.')
  return jpeg
}

/** Shrink one screenshot to an upload-ready File no larger than `maxBytes`. */
export async function shrinkImage(file: File, maxBytes = MAX_UPLOAD_BYTES): Promise<File> {
  const decoded = await decode(file)
  try {
    const size = targetSize(decoded.width, decoded.height)
    const canvas = document.createElement('canvas')
    canvas.width = size.width
    canvas.height = size.height
    const ctx = canvas.getContext('2d')
    if (!ctx) throw new ImageDecodeError(file.name)
    ctx.drawImage(decoded.source, 0, 0, size.width, size.height)
    for (const q of QUALITIES) {
      const blob = await encode(canvas, q)
      if (blob.size <= maxBytes) return new File([blob], shrunkName(file.name, blob.type), { type: blob.type })
    }
    throw new ImageTooLargeError(file.name)
  } finally {
    decoded.release()
  }
}
