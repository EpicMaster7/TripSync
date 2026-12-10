import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
const backend='http://127.0.0.1:8000'
export default defineConfig({plugins:[react()],server:{host:'127.0.0.1',proxy:{
  '/auth':backend,'/me':backend,
  '/trips':{target:backend,bypass(req){if(req.headers.accept?.includes('text/html'))return '/index.html'}},
  '/invites':backend,'/health':backend,'/ready':backend,
  '/ws':{target:backend.replace('http','ws'),ws:true}
}}})
