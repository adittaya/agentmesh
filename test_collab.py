import aiohttp
import asyncio

async def test_collab_tools():
    url = 'https://agentmesh-aoq.pages.dev'
    async with aiohttp.ClientSession() as session:
        # 1. Initialize
        print("1. initialize")
        async with session.post(f'{url}/Collab/MCP', json={"jsonrpc":"2.0","method":"initialize","id":1}) as resp:
            data = await resp.json()
            print(f"   status={resp.status}, error={data.get('error', 'none')}")
            if "error" not in data:
                print(f"   Server: {data.get('result', {}).get('name')}")
                print(f"   Version: {data.get('result', {}).get('version')}")
        
        # 2. List tools
        print("2. tools/list")
        async with session.post(f'{url}/Collab/MCP', json={"jsonrpc":"2.0","method":"tools/list","id":2}) as resp:
            data = await resp.json()
            print(f"   status={resp.status}, error={data.get('error', 'none')}")
            if "error" not in data:
                tools = data.get("result", {}).get("tools", [])
                print(f"   Tools count: {len(tools)}")
                for t in tools[:3]:
                    print(f"   - {t.get('name')}: {t.get('description', '')[:50]}")
        
        # 3. Call a tool (colab_start_runtime)
        print("3. tools/call (colab_start_runtime)")
        async with session.post(f'{url}/Collab/MCP', json={"jsonrpc":"2.0","method":"tools/call","id":3,"params":{"name":"colab_start_runtime","params":{}}}) as resp:
            data = await resp.json()
            print(f"   status={resp.status}, error={data.get('error', 'none')[:80] if 'error' in data else 'none'}")

if __name__ == "__main__":
    asyncio.run(test_collab_tools())