export type ConnectionState = 'connecting' | 'live' | 'reconnecting' | 'signed-out'
export type TripEvent = {type:string; trip_id:number; sequence:number; item_id?:number; version?:number; fields?:{title?:string}}

export function watchTrip(id:number, changed:()=>void, status:(state:ConnectionState)=>void,
  activity:(event:TripEvent)=>void):()=>void {
  let ws:WebSocket|null=null, disposed=false, timer:number|undefined, attempt=0, cursor:number|undefined
  function connect(){
    if(disposed)return
    status(attempt ? 'reconnecting' : 'connecting')
    const scheme=location.protocol==='https:'?'wss:':'ws:'
    ws=new WebSocket(`${scheme}//${location.host}/ws/trips/${id}${cursor===undefined?'':`?after=${cursor}`}`)
    ws.onmessage=(message)=>{
      try {
        const event=JSON.parse(message.data) as TripEvent
        if(event.trip_id!==id || !Number.isInteger(event.sequence))return
        if(event.type==='ready'){
          cursor=event.sequence;attempt=0;status('live');changed();return
        }
        if(event.type==='resync.required'){
          cursor=event.sequence;changed();return
        }
        if(cursor!==undefined && event.sequence<=cursor)return
        cursor=event.sequence
        changed();activity(event)
      } catch { /* A malformed message must not corrupt the replay cursor. */ }
    }
    ws.onclose=(event)=>{
      if(disposed)return
      if(event.code===1008){status('signed-out');changed();return}
      status('reconnecting')
      const delay=Math.min(15000,500*2**attempt)+Math.random()*250
      attempt=Math.min(attempt+1,5);timer=window.setTimeout(connect,delay)
    }
  }
  connect()
  return ()=>{disposed=true;window.clearTimeout(timer);ws?.close()}
}
