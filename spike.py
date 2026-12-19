import asyncio, json
from dotenv import load_dotenv
load_dotenv()
from app.meko import Meko


def show(label, obj):
    print('-----', label)
    print(json.dumps(obj, indent=2, default=str)[:1500])


async def main():
    async with Meko('spike:intake') as a, Meko('spike:policy') as b:
        print('tools:', sorted((await a.schemas()).keys()))
        conv = await a.call('conversation_create', title='SPIKE case-0', metadata={'case_id': 'case-0'})
        show('conversation_create', conv)
        cid = conv.get('conversation_id') or conv.get('id')  
        await a.call('conversation_add_message', conversation_id=cid, input='intake: case-0',
                     output=json.dumps({'amount': 4200}), reasoning='Parsed the request.',
                     plan=['policy check', 'vendor check'], metadata={'event_id': 'e1', 'kind': 'agent.turn'})
        await b.call('conversation_add_message', conversation_id=cid, input='policy: case-0',
                     output=json.dumps({'clause': '4.2'}), reasoning='Found the quotes rule.',
                     plan=['hand off to vendor agent'], metadata={'event_id': 'e2', 'parent_id': 'e1'})
        show('memory_add', await a.call('memory_add', conversation_id=cid,
             text='VENDOR_RISK: Acme Ltd delivered late twice in 2026. REASON: PO-087 and PO-091.'))
        show('memory_search (same conversation)', await a.call('memory_search', scope='read', query='vendor late deliveries', limit=20, conversation_id=cid))
        conv2 = await a.call('conversation_create', title='SPIKE case-1', metadata={'case_id': 'case-1'})
        cid2 = conv2.get('id')
        show('memory_search (OTHER conversation)', await a.call('memory_search', scope='read', query='vendor late deliveries', limit=20, conversation_id=cid2))
        show('conversation_get', await a.call('conversation_get', scope='read', conversation_id=cid))

asyncio.run(main())