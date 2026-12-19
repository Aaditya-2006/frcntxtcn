# app/meko.py - the only module that talks to Meko (MCP over streamable HTTP)
import asyncio, json, os
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = os.getenv('MEKO_MCP_URL', 'https://mcp.mekodata.ai/mcp')


class MekoError(RuntimeError):
    pass

def _types(spec):
    # every JSON type a property accepts, looking inside anyOf / oneOf
    found = set()
    if 'type' in spec:
        t = spec['type']
        found.update(t if isinstance(t, list) else [t])
    for key in ('anyOf', 'oneOf'):
        for sub in spec.get(key, []):
            found |= _types(sub)
    return found


def _fit(spec, value):
    # the server wants a string where we like a dict or list: encode it
    if isinstance(value, (dict, list)):
        types = _types(spec)
        if 'string' in types and not (types & {'object', 'array'}):
            return json.dumps(value)
    return value

class Meko:
    def __init__(self, agent_id):
        self.agent_id = agent_id
        self.datapack_id = os.environ['MEKO_DATAPACK_ID']
        self._stack = AsyncExitStack()
        self._props = None

    async def __aenter__(self):
        key = os.environ['MEKO_API_KEY']
        http = await self._stack.enter_async_context(httpx.AsyncClient(
            headers={
                'Authorization': 'Bearer ' + key,
                'User-Agent': 'meko-mcp-installer/1.0',
                'Connection': 'close',
            },
            limits=httpx.Limits(max_keepalive_connections=0),
            timeout=httpx.Timeout(30, read=300),
            follow_redirects=True,
        ))
        streams = await self._stack.enter_async_context(
            streamable_http_client(URL, http_client=http))
        self.session = await self._stack.enter_async_context(
            ClientSession(streams[0], streams[1]))      # streams[2] (session id) exists only on 1.x
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def schemas(self):
        if self._props is None:
            tools = (await self.session.list_tools()).tools
            self._full = {t.name: (t.inputSchema or {}) for t in tools}
            self._props = {n: set(s.get('properties', {})) for n, s in self._full.items()}
            Path('docs').mkdir(exist_ok=True)
            Path('docs/meko_tool_schemas.json').write_text(json.dumps(self._full, indent=2))
        return self._props

    async def call(self, tool, scope='write', **args):
        props = (await self.schemas()).get(tool)
        if props is None:
            raise MekoError('unknown tool ' + tool)
        base = {'scope': scope, 'agent_id': self.agent_id, 'datapack_id': self.datapack_id}
        if props:
            dropped = [k for k in args if k not in props]
            if dropped:
                print('[meko]', tool, 'ignores unknown arguments:', dropped)
            args = {k: v for k, v in args.items() if k in props and v is not None}
            base = {k: v for k, v in base.items() if k in props and v is not None}
        specs = self._full[tool].get('properties', {})
        args = {k: _fit(specs.get(k, {}), v) for k, v in args.items()}
        payload = base | args
        last = None
        for attempt in range(3):
            try:
                res = await self.session.call_tool(tool, payload)
                break
            except Exception as e:
                last = e
                await asyncio.sleep(1.5 * (attempt + 1))
        else:
            raise MekoError(tool + ': ' + str(last)) from last
        text = ''.join(getattr(c, 'text', '') for c in res.content)
        if res.isError:
            raise MekoError(tool + ' failed: ' + text[:500])
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise MekoError(tool + ' returned non-JSON: ' + text[:500])
        if isinstance(data, dict) and data.get('error'):
            raise MekoError(f"{tool} error: {data['error']}")
        return data