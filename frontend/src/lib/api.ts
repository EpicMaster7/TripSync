import type {Item} from '../types'
let csrf = ''
export function setCsrf(token: string){ csrf = token }
export type Conflict = {code:string; message:string; current?:Item|null}
export class ApiError extends Error {
  constructor(public status: number, message: string, public detail?:Conflict){super(message)}
}
export async function api<T>(path:string, options:RequestInit={}):Promise<T>{
  const method=options.method || 'GET'
  const keyed=method!=='GET' && /^\/trips\/\d+\/items(?:\/\d+)?(?:\?|$)/.test(path)
  const headers=new Headers(options.headers)
  if(options.body && !headers.has('Content-Type'))headers.set('Content-Type','application/json')
  if(method!=='GET'&&csrf)headers.set('X-CSRF-Token',csrf)
  if(keyed && !headers.has('Idempotency-Key'))headers.set('Idempotency-Key',crypto.randomUUID())
  let response:Response|undefined
  for(let attempt=0;attempt<2;attempt++){
    try {
      response=await fetch(path,{...options,credentials:'same-origin',headers})
      if(!keyed || ![502,503,504].includes(response.status) || attempt===1)break
    }catch(error){if(!keyed || attempt===1)throw error}
    await new Promise(resolve=>setTimeout(resolve,250))
  }
  if(!response)throw new Error('Connection interrupted. Retry with the same draft.')
  if(!response.ok){
    const error: {detail?: string | {msg:string}[] | Conflict} = await response.json().catch(()=>({detail:'Request failed'}))
    const detail=error.detail
    const message=Array.isArray(detail)?detail.map(e=>e.msg).join('; '):typeof detail==='object'?detail.message:(detail || response.statusText)
    throw new ApiError(response.status,message,typeof detail==='object'&&!Array.isArray(detail)?detail:undefined)
  }
  if(response.status===204) return undefined as T
  return await response.json() as T
}
export const json=(value:unknown)=>JSON.stringify(value)
