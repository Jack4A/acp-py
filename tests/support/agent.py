"""Deterministic stdio ACP peer for failure-path tests, never a real-agent substitute."""
import json
import os
import subprocess
import sys
import copy
import time

sessions = {}
pending = {}
waiting = {}
authenticated = not bool(os.environ.get("ACP_TEST_REQUIRE_AUTH"))
client_caps = {}
model_configs = {}
close_attempts = 0
def lifecycle(action, sid):
    path = os.environ.get('ACP_TEST_LIFECYCLE_FILE')
    if path:
        with open(path, 'a') as out: out.write(action + ':' + sid + '\n')
def config(sid):
    if not os.environ.get('ACP_TEST_SETTINGS'): return None
    if sid not in model_configs:
        def select(id,category,current,values):
            return {'id':id,'name':id,'category':category,'type':'select','currentValue':current,'options':[{'value':v,'name':v} for v in values]}
        models=select('different-model-id','model','one',['one','two'])
        if os.environ.get('ACP_TEST_SETTINGS')=='grouped':
            models['options']=[{'group':'provider','name':'Provider','options':models['options']}]
        model_configs[sid]=[models,select('reasoning_effort','thought_level','low',['low','high']),select('collaboration_mode','collaboration_mode','default',['default','plan']),select('mode','mode','read-only',['read-only','workspace-write','agent','agent-full-access'])]
        if os.environ.get('ACP_TEST_SETTINGS')=='claude':
            model_configs[sid]=[models,select('mode','mode','default',['default','acceptEdits','auto','plan','bypassPermissions'])]
    return model_configs[sid]
store = os.environ.get("ACP_TEST_STORE")
if store and os.path.exists(store):
    sessions = json.load(open(store))
def save():
    if store:
        with open(store, "w") as out: json.dump(sessions, out)
def commands(sid):
    send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":sid,"update":{"sessionUpdate":"available_commands_update","availableCommands":[{"name":"compact","description":"Native fixture compaction"}]}}})

def send(message):
    print(json.dumps(message, ensure_ascii=False), flush=True)

def reply(request_id, result):
    send({'jsonrpc':'2.0','id':request_id,'result':result})

def text(session_id, value):
    send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':session_id,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':value}}}})

for line in sys.stdin:
    message = json.loads(line)
    method = message.get('method')
    params = message.get('params', {})
    request_id = message.get('id')
    if method == 'initialize':
        client_caps = params.get('clientCapabilities', {})
        if os.environ.get('ACP_TEST_PID_FILE'):
            with open(os.environ['ACP_TEST_PID_FILE'], 'w') as out:
                out.write(str(os.getpid()))
        if os.environ.get('ACP_TEST_STALL_INITIALIZE'):
            continue
        reply(request_id, {'protocolVersion':1,'agentCapabilities':{'loadSession':True,'sessionCapabilities':{'resume':{},'list':{},'close':{}}},'_meta':{'steering':{'supported':True}},'authMethods':[{'id':'agent-login','name':'Fixture login'},{'id':'url-login','name':'Fixture URL login'},{'id':'terminal-login','name':'Fixture terminal','type':'terminal','args':['--login']}], 'agentInfo':{'name':'fixture','version':'1'}})
    elif method == 'authenticate':
        if params['methodId']=='url-login':
            pid='auth-'+str(request_id)
            pending[pid]=(request_id,None)
            send({'jsonrpc':'2.0','id':pid,'method':'elicitation/create','params':{'requestId':request_id,'mode':'url','message':'Local fixture OAuth consent (not a real provider)','elicitationId':'fixture-login','url':'http://127.0.0.1:8765/fixture-oauth'}})
        else:
            authenticated=True
            reply(request_id,{})
    elif method == 'session/new':
        if not authenticated:
            send({'jsonrpc':'2.0','id':request_id,'error':{'code':-32000,'message':'Authentication required'}})
            continue
        sid = 's-' + str(len(sessions) + 1)
        sessions[sid] = ''
        lifecycle('new', sid)
        time.sleep(float(os.environ.get('ACP_TEST_SESSION_DELAY', '0')))
        save()
        commands(sid)  # Intentionally before session/new response.
        result={'sessionId':sid}
        if config(sid):result['configOptions']=config(sid)
        reply(request_id, result)
    elif method == 'session/set_config_option':
        sid=params['sessionId'];options=config(sid) or []
        option=next((o for o in options if o['id']==params['configId']),None)
        choices=[] if option is None else [x['value'] for group in option['options'] for x in (group['options'] if 'options' in group else [group])]
        if option is None or params['value'] not in choices:
            send({'jsonrpc':'2.0','id':request_id,'error':{'code':-32602,'message':'Invalid configuration'}})
        elif os.environ.get('ACP_TEST_REFUSE_MODEL') and params['configId']=='different-model-id':
            reply(request_id,{'configOptions':options})
        else:
            previous=copy.deepcopy(options)
            option['currentValue']=params['value']
            update={'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'config_option_update','configOptions':options}}}
            timing=os.environ.get('ACP_TEST_CONFIG_NOTIFY')
            if timing=='before':send(update)
            reply(request_id,{'configOptions':previous if timing else options})
            if timing=='after':
                time.sleep(0.1)
                send(update)
    elif method in ('session/resume', 'session/load'):
        sid = params['sessionId']
        if sid not in sessions:
            send({'jsonrpc':'2.0','id':request_id,'error':{'code':-32001,'message':'Unknown session'}})
        else:
            commands(sid)
            if method == 'session/load': text(sid, sessions[sid])
            result={}
            if config(sid):result['configOptions']=config(sid)
            reply(request_id, result)
    elif method == 'session/list':
        reply(request_id, {'sessions':[{'sessionId':sid,'cwd':os.getcwd()} for sid in sessions]})
    elif method == 'session/close':
        close_attempts += 1
        lifecycle('close', params['sessionId'])
        time.sleep(float(os.environ.get('ACP_TEST_CLOSE_DELAY', '0')))
        if close_attempts <= int(os.environ.get('ACP_TEST_CLOSE_FAILURES', '0')):
            send({'jsonrpc':'2.0','id':request_id,'error':{'code':-32603,'message':'Temporary close failure'}})
        else:
            reply(request_id, {})
    elif method == '_session/steering':
        sid=params['sessionId']
        if sid not in waiting: reply(request_id, {'outcome':'promptRequired','reason':'noRunningTurn'})
        else:
            reply(request_id, {'outcome':'injected'})
            text(sid, params['prompt'][0]['text'])
            reply(waiting.pop(sid), {'stopReason':'end_turn'})
    elif method == 'session/prompt':
        sid = params['sessionId']
        prompt = params['prompt'][0]['text']
        if prompt == 'crash':
            os._exit(17)
        elif prompt == 'wait':
            waiting[sid] = request_id
            send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'tool_call','toolCallId':'wait','title':'Waiting','status':'in_progress','kind':'execute'}}})
        elif prompt in ('permission', 'question', 'question_finish', 'question_async', 'permission_remote_cancel'):
            pid = 'permission-' + sid
            pending[pid] = (request_id, sid)
            if prompt in ('question','question_finish','question_async'):
                send({'jsonrpc':'2.0','id':pid,'method':'elicitation/create','params':{'sessionId':sid,'mode':'form','message':'Confirm test question','_meta':{'codex':{'delivery':'async'}} if prompt=='question_async' else {},'requestedSchema':{'type':'object','properties':{'color':{'type':'string','enum':['red','blue']}}}}})
                if prompt=='question_finish':
                    pending.pop(pid)
                    reply(request_id,{'stopReason':'end_turn'})
                continue
            send({'jsonrpc':'2.0','id':pid,'method':'session/request_permission','params':{'sessionId':sid,'toolCall':{'toolCallId':'permission','title':'Fixture operation','status':'pending','kind':'execute'},'options':[{'optionId':'allow','name':'Allow once','kind':'allow_once'},{'optionId':'reject','name':'Reject once','kind':'reject_once'}]}})
            if prompt=='permission_remote_cancel':
                pending.pop(pid)
                send({'jsonrpc':'2.0','method':'$/cancel_request','params':{'requestId':pid}})
                reply(request_id,{'stopReason':'cancelled'})
        elif prompt == 'tools':
            def tool(event, key, **fields):
                update = dict(sessionUpdate=event, toolCallId=key, **fields)
                send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':update}})
            tool('tool_call', 'a', name='read_file', title='Read', kind='read', status='pending', rawInput={'path':'x'})
            tool('tool_call', 'b', title='Search', status='in_progress')
            tool('tool_call_update', 'a', status='in_progress', title='Reading x', content=[{'type':'terminal','terminalId':'t'}])
            tool('tool_call_update', 'b', status='failed', rawOutput='missing')
            tool('tool_call_update', 'a', status='completed', rawInput=None, name=None, content=[], rawOutput={'value':42})
            tool('tool_call_update', 'a', status='completed')
            text(sid, 'done')
            reply(request_id, {'stopReason':'end_turn'})
        elif prompt == 'metadata':
            def update(value): send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':value}})
            update({'sessionUpdate':'plan','entries':[{'content':'Inspect code','priority':'high','status':'in_progress'}]})
            update({'sessionUpdate':'usage_update','used':53,'size':200})
            update({'sessionUpdate':'tool_call','toolCallId':'inspect','title':'Inspect code','kind':'read','status':'in_progress'})
            update({'sessionUpdate':'tool_call_update','toolCallId':'inspect','status':'completed','content':[{'type':'diff','path':'file.rs','oldText':'before','newText':'after'}]})
            update({'sessionUpdate':'agent_thought_chunk','content':{'type':'text','text':'Thinking'}})
            update({'sessionUpdate':'notice','severity':'info','title':'Fixture notice'})
            reply(request_id, {'stopReason':'end_turn'})
        elif prompt in ('auto_compact','completed_compact'):
            waiting[sid]=request_id
            send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'compaction_update','compactionId':'auto-1','status':'in_progress' if prompt=='auto_compact' else 'completed'}}})
            if prompt=='completed_compact':
                send({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'compaction_summary_chunk','compactionId':'auto-1','content':{'type':'text','text':'Retained summary'}}}})
        else:
            if prompt.startswith('remember '): sessions[sid] = prompt[len('remember '):]
            save()
            value = sessions[sid] if prompt == 'recall' else prompt
            if prompt == '/compact': value = 'NATIVE_COMPACT_DONE'
            if prompt == 'flood':
                for i in range(1024): text(sid, str(i))
            elif prompt == 'burst':
                for i in range(120): text(sid, str(i))
            elif prompt == 'child':
                child = subprocess.Popen(['sleep', '60'])
                value = str(child.pid)
            elif prompt == 'stderr':
                print('中文日志' * 2000, file=sys.stderr, flush=True)
            text(sid, value)
            reply(request_id, {'stopReason':'end_turn'})
    elif method == 'session/cancel':
        for pid, (original, sid) in list(pending.items()):
            if sid == params['sessionId']:
                pending.pop(pid)
                send({'jsonrpc':'2.0','method':'$/cancel_request','params':{'requestId':pid}})
                reply(original, {'stopReason':'cancelled'})
        if params['sessionId'] in waiting:
            reply(waiting.pop(params['sessionId']), {'stopReason':'cancelled'})
    elif method is None and request_id in pending:
        original, sid = pending.pop(request_id)
        if sid is None:
            if message.get('result',{}).get('action')=='accept':
                authenticated=True
                send({'jsonrpc':'2.0','method':'elicitation/complete','params':{'elicitationId':'fixture-login'}})
                reply(original,{})
            else:
                send({'jsonrpc':'2.0','id':original,'error':{'code':-32000,'message':'Fixture login declined'}})
            continue
        if message.get('result',{}).get('action')=='accept':
            text(sid,'answered:'+message['result'].get('content',{}).get('color',''))
            reply(original,{'stopReason':'end_turn'})
            continue
        outcome = message.get('result', {}).get('outcome', {})
        text(sid, 'allowed' if outcome.get('optionId') == 'allow' else 'denied')
        reply(original, {'stopReason':'end_turn'})
    elif method and request_id is not None:
        send({'jsonrpc':'2.0','id':request_id,'error':{'code':-32601,'message':'Unknown method'}})
