/**
 * fitImage keeps a picture sent through the API under Vercel's body limit.
 * jsdom has no image decoding or canvas, so both are stubbed.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { fitImage } from '../fit-image'

const MB = 1024 * 1024

function file(type: string, size: number, name = 'cover.png'): File {
  const f = new File(['x'], name, { type })
  Object.defineProperty(f, 'size', { value: size })
  return f
}

let widths: number[]
let bytesFor: (width: number) => number
const close = vi.fn()
const createImageBitmap = vi.fn(async () => ({ width: 8000, height: 4000, close }))

beforeEach(() => {
  widths = []
  bytesFor = () => 10
  vi.stubGlobal('createImageBitmap', createImageBitmap)
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage: vi.fn(),
    fillRect: vi.fn(),
  } as never)
  vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation(function (this: HTMLCanvasElement, cb, type) {
    widths.push(this.width)
    cb(new Blob(['x'.repeat(bytesFor(this.width))], { type }))
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
  createImageBitmap.mockClear()
  close.mockClear()
})

describe('fitImage', () => {
  it('sends every file as it is where no limit is set', async () => {
    const big = file('image/png', 20 * MB)
    expect(await fitImage(big)).toBe(big)
    expect(createImageBitmap).not.toHaveBeenCalled()
  })

  it('reads the limit the Vercel build sets', async () => {
    vi.stubEnv('NEXT_PUBLIC_API_IMAGE_MAX_BYTES', String(4 * MB))
    vi.resetModules()
    const { fitImage: onVercel } = await import('../fit-image')
    const small = file('image/png', 4 * MB)
    expect(await onVercel(small)).toBe(small)
    expect((await onVercel(file('image/png', 4 * MB + 1))).type).toBe('image/jpeg')
  })

  it('scales a larger picture down and names it after what it now is', async () => {
    const out = await fitImage(file('image/png', 9 * MB, 'my.cover.png'), 4 * MB)
    expect(widths).toEqual([2560])
    expect(out.name).toBe('my.cover.jpg')
    expect(out.type).toBe('image/jpeg')
    expect(close).toHaveBeenCalled()
  })

  it('goes smaller until it fits', async () => {
    bytesFor = (width) => (width > 1600 ? 200 : 50)
    await fitImage(file('image/jpeg', 9 * MB), 100)
    expect(widths).toEqual([2560, 1600])
  })

  it('refuses a large GIF rather than drop its animation', async () => {
    await expect(fitImage(file('image/gif', 9 * MB), 4 * MB)).rejects.toThrow('under 4 MB')
    expect(createImageBitmap).not.toHaveBeenCalled()
  })

  it('says so when the picture cannot be read', async () => {
    createImageBitmap.mockRejectedValueOnce(new Error('decode'))
    await expect(fitImage(file('image/png', 9 * MB), 4 * MB)).rejects.toThrow("couldn't be read")
  })
})
