import { createFile, Log } from "./vendor/mp4box.all.mjs";

Log.setLogLevel(Log.error);
const MIB = 1024 * 1024;
const INDEX_LIMIT = 16 * MIB;

export class MediaRequestError extends Error {
  constructor(status) {
    super(`回放媒体请求失败（HTTP ${status}）`);
    this.httpStatus = status;
  }
}
export class MediaLimitError extends Error {}

const encoder = new TextEncoder();
const decoder = new TextDecoder();
function bytesAt(bytes, position, target) {
  return target.every((value, index) => bytes[position + index] === value);
}
function findBytes(bytes, target, start = 0) {
  for (let i = start; i <= bytes.length - target.length; i++) {
    if (bytesAt(bytes, i, target)) return i;
  }
  return -1;
}
function joinBytes(chunks, length) {
  const result = new Uint8Array(length);
  let position = 0;
  for (const chunk of chunks) {
    result.set(chunk, position);
    position += chunk.byteLength;
  }
  return result;
}

function contentRange(value) {
  const match = /^bytes (\d+)-(\d+)\/(\d+)$/i.exec(value || "");
  if (!match) throw new Error("Missing or invalid Content-Range");
  const [start, last, total] = match.slice(1).map(Number);
  if (![start, last, total].every(Number.isSafeInteger) || start > last || last >= total) {
    throw new Error("Invalid Content-Range bounds");
  }
  return { start, end: last + 1, total };
}

export function parseMultipart(buffer, boundary) {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  const marker = encoder.encode(`--${boundary}`);
  let position = findBytes(bytes, marker);
  if (!boundary || boundary.length > 70 || position < 0 || position > 1024) throw new Error("Invalid multipart boundary");
  const parts = [];
  while (true) {
    if (!bytesAt(bytes, position, marker)) throw new Error("Invalid multipart delimiter");
    position += marker.length;
    if (bytes[position] === 45 && bytes[position + 1] === 45) break;
    if (bytes[position] !== 13 || bytes[position + 1] !== 10) throw new Error("Invalid multipart headers");
    position += 2;
    const headerEnd = findBytes(bytes, [13, 10, 13, 10], position);
    if (headerEnd < 0 || headerEnd - position > 8192) throw new Error("Invalid multipart headers");
    const headers = decoder.decode(bytes.subarray(position, headerEnd));
    const values = [...headers.matchAll(/^Content-Range:\s*([^\r\n]+)\r?$/gim)];
    if (values.length !== 1) throw new Error("Invalid multipart Content-Range");
    const range = contentRange(values[0][1].trim());
    position = headerEnd + 4;
    const data = bytes.subarray(position, position + range.end - range.start);
    if (data.length !== range.end - range.start) throw new Error("Truncated multipart payload");
    parts.push({ ...range, data });
    position += data.length;
    if (bytes[position] !== 13 || bytes[position + 1] !== 10) throw new Error("Truncated multipart payload");
    position += 2;
  }
  if (!parts.length) throw new Error("Empty multipart response");
  return parts;
}

function waitForRetry(ms, signal) {
  signal?.throwIfAborted();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", cancel);
      resolve();
    }, ms);
    function cancel() {
      clearTimeout(timer);
      reject(signal.reason);
    }
    signal?.addEventListener("abort", cancel, { once: true });
  });
}

export function createRangeReader(url, {
  signal, fetchImpl = fetch, onBytes = () => {}, maxMediaBytes = Infinity, refreshUrl, onRetry,
  stats = { requests: 0, transferred_bytes: 0 },
} = {}) {
  let total = null;
  let validator = null;
  let refresh;
  let generation = 0;

  async function request(headers) {
    // A bare URL failing at byte zero needs the player, not another Range.
    const firstProbe = stats.requests === 0 && !!headers;
    for (let attempt = 0; ; attempt++) {
      signal?.throwIfAborted();
      const version = generation;
      stats.requests++;
      const response = await fetchImpl(url, {
        headers, credentials: "include", signal: AbortSignal.any([AbortSignal.timeout(30000), ...(signal ? [signal] : [])]),
      });
      if (firstProbe || ![500, 502, 503, 504].includes(response.status) || attempt >= 3) return response;
      await response.body?.cancel().catch(() => {});
      stats.retries = (stats.retries || 0) + 1;
      onRetry?.(response.status, attempt + 1);
      await waitForRetry(400 * 2 ** attempt, signal);
      // Concurrent failed batches share one new URL. Keep the original
      // validator and byte offsets so the next read verifies the same file.
      if (attempt === 1 && refreshUrl && generation === version && generation < 2) {
        refresh ??= refreshUrl().then(next => {
          url = next;
          generation++;
          refresh = null;
        });
        await refresh;
      }
    }
  }

  function checkValidator(response) {
    const etag = response.headers.get("ETag");
    const currentValidator = etag && !etag.startsWith("W/") ? etag : response.headers.get("Last-Modified");
    if (validator && currentValidator && validator !== currentValidator) throw new Error("Media resource changed during download");
    if (!validator) validator = currentValidator;
  }
  return {
    stats,
    get total() { return total; },
    // Player URLs support a regular GET for the prefix. Stop as soon as
    // MP4Box has the index or asks to jump over the video payload.
    async readPrefix(consume) {
      signal?.throwIfAborted();
      const response = await request();
      let stream;
      try {
        if (response.status !== 200) throw new MediaRequestError(response.status);
        total = Number(response.headers.get("Content-Length"));
        if (total > maxMediaBytes) throw new MediaLimitError("回放文件超过 1 GB，请使用命令行 audio 下载");
        if (!Number.isSafeInteger(total) || total <= 0 || !["identity", null].includes(response.headers.get("Content-Encoding"))) {
          throw new Error("Unknown media byte layout");
        }
        checkValidator(response);
        stream = response.body.getReader();
        let start = 0;
        while (start < total) {
          const { done, value } = await stream.read();
          if (done) throw new Error("Truncated MP4 prefix");
          const end = start + value.byteLength;
          stats.transferred_bytes += value.byteLength;
          onBytes();
          if (end > total || end > INDEX_LIMIT) throw new Error("MP4 index exceeds probe budget");
          if (!consume({ start, end, data: value })) break;
          start = end;
        }
      } finally {
        if (stream) {
          await stream.cancel().catch(() => {});
          stream.releaseLock();
        } else await response.body?.cancel().catch(() => {});
      }
    },
    async read(ranges) {
      signal?.throwIfAborted();
      const requested = ranges.map(({ start, end }) => ({ start, end: total ? Math.min(end, total) : end }));
      if (!requested.length || requested.some(({ start, end }) => !Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || end <= start)) {
        throw new Error("Invalid requested byte ranges");
      }
      const headers = { Range: `bytes=${requested.map(({ start, end }) => `${start}-${end - 1}`).join(",")}` };
      if (validator) headers["If-Range"] = validator;
      const response = await request(headers);
      let streamReader;
      try {
        // Never consume a full video when a server ignores or rejects Range.
        if (response.status !== 206) {
          if (![200, 400, 405, 406, 416, 431, 501].includes(response.status)) throw new MediaRequestError(response.status);
          throw new Error(`Range unsupported or resource changed (HTTP ${response.status})`);
        }
        const declaredRange = response.headers.get("Content-Range");
        if (declaredRange && contentRange(declaredRange).total > maxMediaBytes) throw new MediaLimitError("回放文件超过 1 GB，请使用命令行 audio 下载");
        if (response.headers.get("Content-Encoding") && response.headers.get("Content-Encoding") !== "identity") throw new Error("Encoded range response is unsupported");
        const limit = requested.reduce((sum, r) => sum + r.end - r.start, 0) + Math.max(4096, requested.length * 1024);
        if (Number(response.headers.get("Content-Length")) > limit) throw new Error("Range response exceeds transfer budget");
        const reader = streamReader = response.body.getReader();
        const chunks = [];
        let received = 0;
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          stats.transferred_bytes += value.byteLength;
          onBytes();
          received += value.byteLength;
          if (received > limit) throw new Error("Range response exceeds transfer budget");
          chunks.push(value);
        }
        const bytes = joinBytes(chunks, received);
        const type = response.headers.get("Content-Type") || "";
        const multipart = /^multipart\/byteranges\s*;/i.test(type);
        const boundary = /\bboundary=(?:"([^"]+)"|([^;\s]+))/i.exec(type);
        const parts = multipart ? parseMultipart(bytes, boundary?.[1] || boundary?.[2]) : [{ ...contentRange(response.headers.get("Content-Range")), data: bytes }];
        checkValidator(response);
        parts.sort((a, b) => a.start - b.start);
        for (const [index, part] of parts.entries()) {
          if (part.total > maxMediaBytes) throw new MediaLimitError("回放文件超过 1 GB，请使用命令行 audio 下载");
          if (total !== null && part.total !== total) throw new Error("Media size changed during download");
          total = part.total;
          if (part.data.length !== part.end - part.start) throw new Error("Truncated range payload");
          if (index && part.start < parts[index - 1].end) throw new Error("Overlapping range response");
          if (!requested.some(r => part.start < r.end && part.end > r.start)) throw new Error("Unrequested range response");
        }
        for (const range of requested) {
          let next = range.start;
          for (const part of parts) if (part.start <= next && part.end > next) next = part.end;
          if (next < Math.min(range.end, total)) throw new Error("Incomplete range response");
        }
        return parts;
      } finally {
        if (streamReader) {
          await streamReader.cancel().catch(() => {});
          streamReader.releaseLock();
        } else await response.body?.cancel().catch(() => {});
      }
    },
  };
}

export function planAudioRanges(samples, total, { maxGap = 0, maxSpan = 4 * MIB } = {}) {
  if (!Number.isSafeInteger(maxGap) || maxGap < 0 || maxGap > 65536) throw new Error("Invalid range gap");
  const sorted = samples.map(sample => {
    const start = sample.offset;
    const end = start + sample.size;
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || sample.size <= 0 || end > total) throw new Error("Invalid audio sample offsets");
    return { start, end };
  }).sort((a, b) => a.start - b.start);
  const ranges = [];
  for (const range of sorted) {
    const previous = ranges.at(-1);
    if (previous && range.start - previous.end <= maxGap && range.end - previous.start <= maxSpan) previous.end = Math.max(previous.end, range.end);
    else ranges.push({ ...range });
  }
  return ranges;
}

function remainingRanges(ranges, cached) {
  const sorted = [...cached].sort((a, b) => a.start - b.start);
  return ranges.flatMap(range => {
    const result = [];
    let start = range.start;
    for (const block of sorted) {
      if (block.start >= range.end) break;
      if (block.end <= start) continue;
      if (block.start > start) result.push({ start, end: block.start });
      start = Math.max(start, block.end);
    }
    if (start < range.end) result.push({ start, end: range.end });
    return result;
  });
}

function append(file, part) {
  const buffer = part.data.buffer.slice(part.data.byteOffset, part.data.byteOffset + part.data.byteLength);
  buffer.fileStart = part.start;
  return file.appendBuffer(buffer);
}

export async function inspectAudio(url, options = {}) {
  const reader = createRangeReader(url, options);
  const file = createFile(true);
  const cached = [];
  const chunkSize = options.chunkSize || 64 * 1024;
  let info;
  let error;
  let offset = 0;
  file.onReady = value => { info = value; };
  file.onError = message => { error = new Error(`MP4 parsing failed: ${message}`); };
  function consume(part) {
    if (cached.at(-1)?.end === part.start) cached.at(-1).end = part.end;
    else cached.push({ start: part.start, end: part.end });
    offset = append(file, part);
    if (error) throw error;
    if (!info && (!Number.isSafeInteger(offset) || offset >= reader.total || offset <= part.start)) throw new Error("Cannot locate complete MP4 index");
    return !info && offset === part.end;
  }
  try {
    if (options.streamPrefix) await reader.readPrefix(consume);
    for (let step = 0; !info; step++) {
      if (step >= 512 || reader.stats.transferred_bytes >= INDEX_LIMIT) throw new Error("MP4 index exceeds probe budget");
      const parts = await reader.read([{ start: offset, end: offset + chunkSize }]);
      for (const part of parts) consume(part);
    }
    if (info.isFragmented || file.moov?.mvex) throw new Error("Fragmented MP4 is outside this experiment");
    const track = info.audioTracks.find(item => item.codec.startsWith("mp4a.40."));
    if (!track || !track.nb_samples) throw new Error("No supported AAC track");
    const samples = file.getTrackSamplesInfo(track.id);
    const plans = options.includePlans === false ? [] : [0, 1024, 4096, 65536].map(maxGap => {
      const ranges = remainingRanges(planAudioRanges(samples, reader.total, { maxGap }), cached);
      return { max_gap: maxGap, ranges: ranges.length, requests_128: Math.ceil(ranges.length / 128), payload_bytes: ranges.reduce((sum, r) => sum + r.end - r.start, 0) };
    });
    return { file, reader, track, samples, cached, summary: {
      media_bytes: reader.total, metadata_bytes: reader.stats.transferred_bytes, metadata_requests: reader.stats.requests,
      audio_payload_bytes: samples.reduce((sum, sample) => sum + sample.size, 0),
      duration_seconds: track.duration / track.timescale, codec: track.codec, plans,
    } };
  } catch (error) {
    file.stop();
    throw error;
  }
}

export async function downloadIndexedAudio(index, { batchSize = 128, concurrency = 4, maxGap = 0, signal, onProgress = () => {} } = {}) {
  if (!Number.isInteger(batchSize) || batchSize < 1 || batchSize > 256 || !Number.isInteger(concurrency) || concurrency < 1 || concurrency > 8) throw new Error("Invalid range batching options");
  const { file, reader, track, samples, cached } = index;
  const ranges = remainingRanges(planAudioRanges(samples, reader.total, { maxGap }), cached);
  const batches = [];
  for (let i = 0; i < ranges.length; i += batchSize) batches.push(ranges.slice(i, i + batchSize));
  const chunks = [];
  let extracted = 0;
  let failure;
  file.onError = message => { failure = new Error(`MP4 parsing failed: ${message}`); };
  file.onSegment = (id, user, buffer, count) => {
    chunks.push(buffer);
    extracted = count;
    file.releaseUsedSamples(id, count);
  };
  try {
    signal?.throwIfAborted();
    file.ftyp.major_brand = "M4A ";
    file.ftyp.compatible_brands = ["M4A ", "isom", "iso6"];
    file.setSegmentOptions(track.id, null, { nbSamples: 1000, rapAlignement: false });
    chunks.push(file.initializeSegmentation().buffer);
    file.start();
    onProgress(extracted / track.nb_samples);
    for (let i = 0; i < batches.length; i += concurrency) {
      signal?.throwIfAborted();
      const results = await Promise.allSettled(batches.slice(i, i + concurrency).map(batch => reader.read(batch)));
      for (const result of results) {
        if (result.status === "rejected") throw result.reason;
        for (const part of result.value) append(file, part);
        if (failure) throw failure;
      }
      onProgress(extracted / track.nb_samples);
    }
    file.flush();
    if (failure) throw failure;
    if (extracted !== track.nb_samples) throw new Error(`Incomplete audio track (${extracted}/${track.nb_samples})`);
    onProgress(1);
    const blob = new Blob(chunks, { type: "audio/x-m4a" });
    return { blob, summary: { ...index.summary, ...reader.stats, audio_file_bytes: blob.size,
      saved_percent: 100 * (1 - reader.stats.transferred_bytes / reader.total), audio_requests: batches.length,
      batch_size: batchSize, concurrency, max_gap: maxGap } };
  } finally {
    file.stop();
    chunks.length = 0;
  }
}
