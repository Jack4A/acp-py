#!/usr/bin/env python3
"""Native wire fixture, independent of every ACP package and vendor SDK."""
import json, os, sys
mode=os.environ.get('NATIVE_FIXTURE','claude')
if os.environ.get('NATIVE_PID_FILE'):
 with open(os.environ['NATIVE_PID_FILE'],'a') as f:f.write(str(os.getpid())+'\n')
active=None
sid='native-session'
def send(v): print(json.dumps(v),flush=True)
def csend(text):
 send({'type':'stream_event','event':{'type':'message_start','message':{'id':'msg-1'}}})
 for part in (['x'*64]*int(text) if text.isdecimal() else [text[:2],text[2:]]):send({'type':'stream_event','uuid':'chunk-'+part,'event':{'type':'content_block_delta','delta':{'type':'text_delta','text':part}}})
 send({'type':'result','is_error':False,'result':text})
def xsend(text):
 global active
 send({'method':'item/agentMessage/delta','params':{'threadId':sid,'itemId':'msg-1','delta':text}})
 send({'method':'turn/completed','params':{'threadId':sid,'turn':{'id':'turn-1','status':'completed'}}})
 active=None
for line in sys.stdin:
 v=json.loads(line)
 if mode=='claude':
  if v['type']=='control_request':
   r=v['request'];method=r['subtype']
   result={'models':[{'value':'default','displayName':'Default','supportsEffort':True,'supportedEffortLevels':['low','high']}]} if method=='initialize' else {}
   send({'type':'control_response','response':{'subtype':'success','request_id':v['request_id'],'response':result}})
   if method=='interrupt':send({'type':'result','is_error':False,'result':'Interrupted'})
  elif v['type']=='user':
   text=v['message']['content'][0]['text'];active=text
   if text=='wait':send({'type':'assistant','message':{'id':'msg-wait','content':[{'type':'tool_use','id':'wait','name':'Bash','input':{'command':'wait'}}]}})
   elif text=='permission':send({'type':'control_request','request_id':'permission','request':{'subtype':'can_use_tool','tool_name':'Write','tool_use_id':'write-1','input':{'file_path':'fixture'}}})
   else:csend(text)
  elif v['type']=='control_response':csend('allowed' if v['response']['response'].get('behavior')=='allow' else 'denied')
 else:
  method=v.get('method');p=v.get('params',{});rid=v.get('id')
  if method is None:
   xsend('allowed' if v.get('result',{}).get('decision')=='accept' else 'denied');continue
  if method=='initialized':continue
  if method=='initialize':result={'userAgent':'native-fixture'}
  elif method=='model/list':result={'data':[{'id':'one','displayName':'One','supportedReasoningEfforts':[{'reasoningEffort':'low'},{'reasoningEffort':'high'}]}]}
  elif method in ('thread/start','thread/resume'):result={'thread':{'id':sid},'model':'one','reasoningEffort':'low'}
  elif method=='thread/items/list':result={'data':[{'turnId':'previous','item':{'type':'agentMessage','id':'previous-message','text':'HISTORY_MARKER'}}],'nextCursor':None}
  elif method=='turn/start':
   send({'id':rid,'result':{'turn':{'id':'turn-1'}}});active=p['input'][0]['text']
   send({'method':'turn/started','params':{'threadId':sid,'turn':{'id':'turn-1'}}})
   if active=='wait':send({'method':'item/started','params':{'threadId':sid,'item':{'id':'wait','type':'commandExecution','command':'wait'}}})
   elif active=='permission':send({'id':'approval','method':'item/fileChange/requestApproval','params':{'threadId':sid,'turnId':'turn-1','itemId':'write-1'}})
   else:xsend(active)
   continue
  elif method=='turn/interrupt':
   send({'id':rid,'result':{}});send({'method':'turn/completed','params':{'threadId':sid,'turn':{'id':'turn-1','status':'interrupted'}}});continue
  elif method=='turn/steer':
   send({'id':rid,'result':{'turnId':'turn-1'}});xsend(p['input'][0]['text']);continue
  else:result={}
  send({'id':rid,'result':result})
