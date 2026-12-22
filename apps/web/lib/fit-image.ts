/**
 * Making a picture small enough to send through the API.
 *
 * Most uploads go straight to storage, but a project cover and a chosen
 * thumbnail are sent to the API, and Vercel refuses a request body over 4.5 MB
 * before the API sees it. There (next.config.js sets the limit) a larger
 * picture is scaled down and sent as a JPEG; both are only ever shown small.
 * Anywhere else no limit is set and every file is sent as it is.
 */
const LIMIT = Number(process.env.NEXT_PUBLIC_API_IMAGE_MAX_BYTES) || Infinity

/** Longest sides to try, largest first. */
const SIDES = [2560, 1600, 1024]

export async function fitImage(file: File, maxBytes: number = LIMIT): Promise<File> {
  if (file.size <= maxBytes) return file
  if (file.type === 'image/gif') {
    // Redrawing keeps only the first frame, so an animation would be lost.
    throw new Error(`A GIF must be under ${Math.floor(maxBytes / (1024 * 1024))} MB here`)
  }

  let bitmap: ImageBitmap
  try {
    // `from-image` applies EXIF orientation, which the JPEG made here drops.
    bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' })
  } catch {
    throw new Error("That image couldn't be read")
  }
  try {
    for (const side of SIDES) {
      const blob = await drawJpeg(bitmap, side)
      if (blob && blob.size <= maxBytes) {
        // The API names the stored cover after the file's extension.
        const name = `${file.name.replace(/\.[^.]*$/, '') || 'image'}.jpg`
        return new File([blob], name, { type: 'image/jpeg' })
      }
    }
  } finally {
    bitmap.close()
  }
  throw new Error('That image is too large to upload')
}

function drawJpeg(bitmap: ImageBitmap, side: number): Promise<Blob | null> {
  const scale = Math.min(1, side / Math.max(bitmap.width, bitmap.height))
  const canvas = document.createElement('canvas')
  canvas.width = Math.max(1, Math.round(bitmap.width * scale))
  canvas.height = Math.max(1, Math.round(bitmap.height * scale))
  const ctx = canvas.getContext('2d')
  if (!ctx) return Promise.resolve(null)
  // JPEG has no transparency; without this it comes out black.
  ctx.fillStyle = '#fff'
  ctx.fillRect(0, 0, canvas.width, canvas.height)
  ctx.imageSmoothingQuality = 'high'
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
  return new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.9))
}
