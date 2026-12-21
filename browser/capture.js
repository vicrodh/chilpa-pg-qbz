(() => {
  const LIMIT = 32 * 1024 * 1024;
  const CHUNK = 1024 * 1024;
  const state = { id: '', queue: [], bytes: 0, total: 0, ended: false, error: '', head: 0, stats: null };
  // What the official player did to the captured buffer, for a capture that fails.
  const fresh = () => ({ appends: 0, captured: 0, inits: 0, failed: [], aborts: 0, removes: 0, skipped: {}, unchecked: 0 });
  state.stats = fresh();
  function store() {
    const root = document.getElementById('root'), stack = [], seen = new Set();
    if (!root) return null;
    if (root._reactRootContainer?._internalRoot) stack.push(root._reactRootContainer._internalRoot.current);
    Object.keys(root).filter(k => /^__react(Container|Fiber|InternalInstance)/.test(k)).forEach(k => stack.push(root[k]));
    while (stack.length && seen.size < 80000) {
      const f = stack.pop(); if (!f || seen.has(f)) continue; seen.add(f);
      for (const v of [f.memoizedProps?.store, f.memoizedProps?.value])
        if (v && typeof v.getState === 'function' && typeof v.dispatch === 'function') return v;
      if (f.child) stack.push(f.child); if (f.sibling) stack.push(f.sibling);
    }
    return null;
  }
  function current() { return String(store()?.getState().player?.currentTrack?.id || ''); }
  function queueVersion() {
    const selector = (window.__zbqMods || []).find(module => typeof module.getCurrentPlayqueueVersion === 'function');
    if (!selector) throw Error('Official queue version is unavailable');
    return JSON.stringify(selector.getCurrentPlayqueueVersion(store().getState()));
  }
  // Where an append sits on the track's timeline, from its boxes: an init segment
  // (the sound track's timescale and default sample duration), media with the
  // decode time of its first fragment and the duration of all its samples, or
  // both. Null when the append is not whole boxes this can read.
  function timing(bytes) {
    try {
      const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
      const walk = (start, end) => {
        const found = [];
        for (let at = start; at < end;) {
          if (at + 8 > end) return null;
          let size = view.getUint32(at), head = 8;
          if (size === 1) { size = view.getUint32(at + 8) * 4294967296 + view.getUint32(at + 12); head = 16; }
          else if (size === 0) size = end - at;
          if (size < head || at + size > end) return null;
          found.push([String.fromCharCode(bytes[at + 4], bytes[at + 5], bytes[at + 6], bytes[at + 7]), at + head, at + size]);
          at += size;
        }
        return found;
      };
      const child = (parent, kind) => (parent && walk(parent[1], parent[2]) || []).find(box => box[0] === kind);
      const top = walk(0, bytes.length);
      if (!top) return null;
      const moov = top.find(box => box[0] === 'moov');
      let init = null;
      if (moov) {
        const traks = walk(moov[1], moov[2]).filter(box => box[0] === 'trak');
        const handler = trak => { const hdlr = child(child(trak, 'mdia'), 'hdlr');
          return hdlr ? String.fromCharCode(...bytes.subarray(hdlr[1] + 8, hdlr[1] + 12)) : ''; };
        const sound = traks.find(trak => handler(trak) === 'soun') || traks[0];
        const mdhd = child(child(sound, 'mdia'), 'mdhd'), trex = child(child(moov, 'mvex'), 'trex');
        if (!mdhd) return null;
        init = {init: true, timescale: view.getUint32(mdhd[1] + (bytes[mdhd[1]] === 1 ? 20 : 12)),
          duration: trex ? view.getUint32(trex[1] + 12) : 0};
      }
      let start = null, duration = 0;
      for (const moof of top.filter(box => box[0] === 'moof')) {
        for (const traf of walk(moof[1], moof[2]).filter(box => box[0] === 'traf')) {
          let fallback = init ? init.duration : state.sampleDuration, decode = null;
          for (const [kind, at, end] of walk(traf[1], traf[2])) {
            const flags = view.getUint32(at) & 0xffffff;
            if (kind === 'tfhd' && flags & 8) fallback = view.getUint32(at + 8 + (flags & 1 ? 8 : 0) + (flags & 2 ? 4 : 0));
            else if (kind === 'tfdt') decode = bytes[at] === 1 ? view.getUint32(at + 4) * 4294967296 + view.getUint32(at + 8) : view.getUint32(at + 4);
            else if (kind === 'trun') {
              const count = view.getUint32(at + 4), first = at + 8 + (flags & 1 ? 4 : 0) + (flags & 4 ? 4 : 0);
              const step = 4 * [0x100, 0x200, 0x400, 0x800].filter(bit => flags & bit).length;
              if (first + count * step > end) return null;
              if (flags & 0x100) for (let i = 0; i < count; i++) duration += view.getUint32(first + i * step);
              else if (fallback) duration += count * fallback;
              else return null;
            }
          }
          if (decode === null) return null;
          if (start === null) start = decode;
        }
      }
      const media = start === null ? null : {start, duration};
      return init ? {...init, media} : media;
    } catch (error) { return null; }
  }
  // The element a media source is attached to: the nudge in drain() moves its
  // position, and a page loaded again may never call play() on it.
  const attached = new Map();
  if (typeof URL !== 'undefined' && URL.createObjectURL) {
    const create = URL.createObjectURL;
    URL.createObjectURL = function(object) {
      const url = create.apply(this, arguments);
      if (object instanceof MediaSource) object.__relayUrl = url;
      return url;
    };
  }
  for (const [name, attach] of [['src', (element, value) => { if (typeof value === 'string' && value.startsWith('blob:')) attached.set(value, element); }],
                                ['srcObject', (element, value) => { if (value instanceof MediaSource) value.__relayElement = element; }]]) {
    const property = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, name);
    if (property?.set) Object.defineProperty(HTMLMediaElement.prototype, name, {...property,
      set(value) { attach(this, value); return property.set.call(this, value); }});
  }
  const add = MediaSource.prototype.addSourceBuffer;
  MediaSource.prototype.addSourceBuffer = function(mime) {
    const buffer = add.apply(this, arguments);
    if (/^audio\//i.test(mime) && state.id) {
      buffer.__relayTrack = state.id; this.__relayTrack = state.id;
      state.source=this;state.buffer=buffer;
      const element = this.__relayElement || attached.get(this.__relayUrl);
      attached.delete(this.__relayUrl);
      if (element) state.media = element;
    }
    return buffer;
  };
  const append = SourceBuffer.prototype.appendBuffer;
  SourceBuffer.prototype.appendBuffer = function(data) {
    const tracked = state.id && this === state.buffer;
    let result;
    try { result = append.apply(this, arguments); }
    catch (error) { if (tracked && state.stats.failed.length < 8) state.stats.failed.push(String(error?.name)); throw error; }
    if (tracked) {
      state.stats.appends++;
      const head = data instanceof ArrayBuffer ? new Uint8Array(data, 0, Math.min(8, data.byteLength))
        : new Uint8Array(data.buffer, data.byteOffset, Math.min(8, data.byteLength));
      if (head.length === 8 && String.fromCharCode(head[4], head[5], head[6], head[7]) === 'ftyp') state.stats.inits++;
    }
    if (tracked) {
      const why = this.__relayTrack !== state.id ? 'buffer' : current() !== state.id ? 'track' : state.error ? 'error' : place(data);
      if (why) state.stats.skipped[why] = (state.stats.skipped[why] || 0) + 1;
      else {
      state.stats.captured++;
      if(!state.format){
        const bytes=data instanceof ArrayBuffer?new Uint8Array(data):new Uint8Array(data.buffer,data.byteOffset,data.byteLength);
        for(let i=4;i+46<=bytes.length;i++)if(bytes[i]===100&&bytes[i+1]===102&&bytes[i+2]===76&&bytes[i+3]===97){
          const view=new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength),start=i+12,high=view.getUint32(start+10);
          state.format={codec:'flac',sample_rate:high>>>12,channels:((high>>>9)&7)+1,bits:((high>>>4)&31)+1,
            frames:(high&15)*4294967296+view.getUint32(start+14),md5:Array.from(bytes.subarray(start+18,start+34),b=>b.toString(16).padStart(2,'0')).join('')};break;
        }
      }
      if (state.bytes + data.byteLength > LIMIT) state.error = 'Browser transfer queue exceeded 32 MiB';
      else {
        const copy = data instanceof ArrayBuffer ? new Uint8Array(data.slice(0))
          : new Uint8Array(data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength));
        state.queue.push(copy); state.bytes += copy.length; state.total += copy.length;
      }
      }
    }
    return result;
  };
  // Whether an append continues the capture, and if not why. The relay hands on
  // bytes in the order they come, and the player may append again what it
  // evicted, or out of order: the capture takes the init once, then media from
  // decode time 0, each piece where the one before it ended. A piece already
  // taken is left out; a gap ends the capture before any reader gets the
  // audio after it. An append this cannot read is taken as before, on the
  // official queue having changed since the capture began.
  function place(data) {
    const bytes = data instanceof ArrayBuffer ? new Uint8Array(data) : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
    const found = timing(bytes);
    if (!found) {
      state.stats.unchecked++;
      return queueVersion() === state.previousQueue ? 'queue' : '';
    }
    if (found.init) {
      if (state.format) return 'init';
      if (found.media && found.media.start !== 0) return 'start';
      state.timescale = found.timescale; state.sampleDuration = found.duration;
      if (found.media) state.next = found.media.duration;
      return '';
    }
    if (!state.format) return 'start';
    if (state.next === null) {
      if (found.start !== 0) return 'start';
    } else if (found.start + found.duration <= state.next) return 'repeat';
    else if (found.start !== state.next) {
      state.error = 'Media arrived out of order';
      return 'order';
    }
    state.next = found.start + found.duration;
    return '';
  }
  const abort = SourceBuffer.prototype.abort;
  SourceBuffer.prototype.abort = function() {
    if (state.id && this === state.buffer) state.stats.aborts++;
    return abort.apply(this, arguments);
  };
  const remove = SourceBuffer.prototype.remove;
  SourceBuffer.prototype.remove = function() {
    if (state.id && this === state.buffer) state.stats.removes++;
    return remove.apply(this, arguments);
  };
  const eos = MediaSource.prototype.endOfStream;
  MediaSource.prototype.endOfStream = function() {
    const result = eos.apply(this, arguments);
    if (state.id && this === state.source && this.__relayTrack === state.id) state.ended = true;
    return result;
  };
  // Fetching and MSE buffering remain the web application's work. The browser
  // must not start an audio output; the receiving host owns playback.
  HTMLMediaElement.prototype.play = function() { state.media=this;this.muted = true; return Promise.resolve(); };
  window.__relay = {
    ready() { return !!(window.__zbq?.ready() && store()?.getState().user?.token); },
    localSelected() { return store()?.getState().audioOutputs?.current === 'default-audio-output'; },
    rememberSession() {
      const account = store()?.getState().user;
      const storage = (window.__zbqMods || []).find(module => module.STORAGE_USER_KEY === 'localuser');
      const details = account?.infos || account;
      if (!account?.token || !details?.id || !storage) return false;
      const session = {...details, token: account.token, store: account.store,
        credentialId: details.credential?.id};
      const fields = ['id', 'name', 'initials', 'login', 'avatar', 'email', 'languageCode',
        'countryCode', 'token', 'store', 'partner', 'credentialId', 'credential', 'subscription'];
      const remembered = Object.fromEntries(fields.filter(field => field in session && session[field] !== undefined).map(field => [field, session[field]]));
      localStorage.setItem(storage.STORAGE_USER_KEY, JSON.stringify(remembered));
      return JSON.parse(localStorage.getItem(storage.STORAGE_USER_KEY)).token === account.token;
    },
    async account() {
      const token=store()?.getState().user?.token;
      if(!token)throw Error('Sign in in Firefox');
      const response=await fetch('https://www.qobuz.com/api.json/0.2/user/get',{headers:{'X-App-Id':'798273057','X-User-Auth-Token':token}});
      if(response.status===502||response.status===503||response.status===504)throw Error('QobuzOutage:'+response.status);
      if(!response.ok)throw Error('Firefox account validation failed');
      const result=await response.json(),user=result.user||result;
      if(!user.id)throw Error('Account has no identity');
      return {app_id:'798273057',session:{user_auth_token:token,user_id:user.id,email:'',display_name:user.display_name||user.login||'Qobuz',
        subscription_label:user.credential?.label||user.subscription?.offer||'',entitlements:user.credential?.parameters||{},
        country_code:user.country_code||null,language_code:user.language_code||null}};
    },
    local() {
      const s = store(), o = s?.getState().audioOutputs;
      if (!o?.dictionnary?.['default-audio-output']) return false;
      if (o.current === 'default-audio-output') return true;
      const action = (window.__zbqMods || []).find(m => typeof m.selectAudioOutput === 'function');
      if (action) s.dispatch(action.selectAudioOutput({output:o.dictionnary['default-audio-output']}));
      return false;
    },
    async metadata(id) {
      const token = store()?.getState().user?.token;
      if (!token) throw Error('Sign in on the official page');
      const response = await fetch('https://www.qobuz.com/api.json/0.2/track/get?track_id=' + encodeURIComponent(id),
        {headers:{'X-App-Id':'798273057','X-User-Auth-Token':token}});
      if (response.status === 502 || response.status === 503 || response.status === 504) throw Error('QobuzOutage:' + response.status);
      if (!response.ok) throw Error('Track metadata unavailable');
      const t = await response.json();
      return {kind:'track',ref:'track:'+String(t.id),title:t.title,artist:t.performer?.name || t.album?.artist?.name || '',
        album:t.album?.title || '',duration_ms:Math.round((t.duration || 0)*1000),available:t.streamable !== false};
    },
    async prepare(id,quality=27) {
      // Validate metadata while the official player starts fetching media.
      // The host releases no audio until both results have been checked.
      const [metadata] = await Promise.all([
        this.metadata(id),
        Promise.resolve().then(() => { this.begin(id,quality); window.__zbq.seek(0); })
      ]);
      return metadata;
    },
    begin(id,quality=27) {
      state.previousQueue=queueVersion();
      state.id=String(id);state.queue=[];state.bytes=0;state.total=0;state.ended=false;state.error='';state.head=0;state.format=null;state.source=null;state.buffer=null;state.stats=fresh();
      state.next=null;state.timescale=0;state.sampleDuration=0;
      window.__zbq.setMaxFormat(quality);
      window.__zbq.play([Number(id)],0,'track',String(id));
    },
    stats() {
      const held=[];
      try {
        // A buffer taken off its source throws on `buffered`: the rest still reports.
        const ranges=state.buffer?.buffered;
        for(let i=0;i<(ranges?.length||0)&&i<8;i++)held.push([+ranges.start(i).toFixed(2),+ranges.end(i).toFixed(2)]);
      } catch (error) { held.push(String(error?.name)); }
      return {...state.stats, total: state.total, ended: state.ended, next: state.next,
        at: state.media ? +state.media.currentTime.toFixed(2) : null, buffered: held};
    },
    drain() {
      let encoded='';
      const length=Math.min(state.bytes,CHUNK);
      if(length){
        const batch=new Uint8Array(length);let written=0;
        while(written<length){
          const first=state.queue[0],count=Math.min(first.length-state.head,length-written);
          batch.set(first.subarray(state.head,state.head+count),written);
          written+=count;state.head+=count;state.bytes-=count;
          if(state.head===first.length){state.queue.shift();state.head=0;}
        }
        if(typeof batch.toBase64==='function')encoded=batch.toBase64();
        else {
          const pieces=[];
          for(let i=0;i<batch.length;i+=8192)pieces.push(String.fromCharCode(...batch.subarray(i,i+8192)));
          encoded=btoa(pieces.join(''));
        }
      }
      const duration=state.source?.duration, ranges=state.buffer?.buffered;
      // The stream's own length, not the page's duration: that one can stop short of the
      // closing segment, which then arrives after the buffer already reached it.
      const streamLength=state.format?state.format.frames/state.format.sample_rate:NaN;
      // Read from the captured timeline where the boxes say it, else from the buffer.
      const complete=state.timescale&&state.next!==null&&state.format?.sample_rate
        ?state.next*state.format.sample_rate>=state.format.frames*state.timescale
        :Number.isFinite(streamLength)&&streamLength>0&&ranges?.length&&ranges.end(ranges.length-1)>=streamLength-.001;
      if(!complete&&state.media&&ranges?.length&&!state.buffer.updating&&state.bytes<1024*1024){
        // Ahead within the stretch that holds the play position: the last stretch
        // can be media from elsewhere in the track, and jumping to it skips the gap.
        const at=state.media.currentTime;
        for(let i=0;i<ranges.length;i++)if(ranges.start(i)<=at+.1&&at<ranges.end(i)){
          if(ranges.end(i)-at>5)state.media.currentTime=Math.max(0,ranges.end(i)-.5);
          break;
        }
      }
      return {data:encoded,queued:state.bytes,total:state.total,ended:(state.ended||complete)&&!state.bytes,error:state.error,format:state.format,progress:{cursor:state.media?.currentTime||0,buffered:ranges?.length?ranges.end(ranges.length-1):0,duration:Number.isFinite(duration)?duration:0}};
    },
    // Back to the start before pausing: the official player keeps its position, and
    // a page loaded again for a retry of this track would start where this one ended.
    stop() {
      state.id='';state.queue=[];state.bytes=0;state.head=0;
      window.__zbq?.pause();
      try { window.__zbq?.seek(0); } catch (error) {}
    }
  };
})();
