/** Validate event order independently for each aggregate and subscription. */
export class EventSequence {
  constructor(private sequence = 0) {}

  accept(event: MessageEvent<string>, identityField: 'turn_id' | 'job_id', identity: string) {
    const data = JSON.parse(event.data)
    if (!data || data[identityField] !== identity || event.type === 'stream.reset') {
      throw new Error('stream reset')
    }
    if (!Number.isSafeInteger(data.sequence) || data.sequence <= 0 ||
        (event.lastEventId && event.lastEventId !== String(data.sequence))) {
      throw new Error('invalid event sequence')
    }
    if (data.sequence <= this.sequence) return null
    if (data.sequence !== this.sequence + 1) throw new Error('event gap')
    this.sequence = data.sequence
    return data
  }
}
