import aiohttp
import asyncio
import os

async def test_collab_file_tools():
    url = 'https://agentmesh-aoq.pages.dev'
    async with aiohttp.ClientSession() as session:
        print("Testing Collab tools that might involve files...")
        print()
        
        # Test colab_execute_code with file creation (1KB demo)
        print("1. colab_execute_code (create 1KB file)")
        code = """import os
# Create a test file - 1KB demonstration
with open('/tmp/test_1kb_demo.txt', 'w') as f:
    f.write('A' * 1000)
size = os.path.getsize('/tmp/test_1kb_demo.txt')
print(f'Created file of {size} bytes')
"""
        params = {"name": "colab_execute_code", "params": {"code": code}}
        async with session.post(f'{url}/Collab/MCP', json={"jsonrpc": "2.0", "method": "tools/call", "id": 1, "params": params}) as resp:
            data = await resp.json()
            print(f"   Status: {resp.status}")
            if "error" not in data:
                result = data.get('result', {})
                text = str(result)[:300]
                print(f"   ✅ Result: {text}")
            else:
                print(f"   ❌ Error: {data.get('error', {}).get('message', '')[:100]}")
        print()
        
        # Test colab_upload_file
        print("2. colab_upload_file")
        params = {"name": "colab_upload_file", "params": {"file_path": "/tmp/test_upload_demo.txt", "content": "upload test content"}}
        try:
            async with session.post(f'{url}/Collab/MCP', json={"jsonrpc": "2.0", "method": "tools/call", "id": 2, "params": params}) as resp:
                data = await resp.json()
                print(f"   Status: {resp.status}")
                if "error" not in data:
                    print(f"   ✅ Result: {str(data.get('result', {}))[:200]}")
                else:
                    print(f"   ❌ Error: {data.get('error', {}).get('message', '')[:100]}")
        except Exception as e:
            print(f"   ⚠️ colab_upload_file: {str(e)[:100]}")
        print()
        
        # Test colab_download_file
        print("3. colab_download_file")
        params = {"name": "colab_download_file", "params": {"file_path": "/tmp/test_download_demo.txt"}}
        try:
            async with session.post(f'{url}/Collab/MCP', json={"jsonrpc": "2.0", "method": "tools/call", "id": 3, "params": params}) as resp:
                data = await resp.json()
                print(f"   Status: {resp.status}")
                if "error" not in data:
                    print(f"   ✅ Result: {str(data.get('result', {}))[:200]}")
                else:
                    print(f"   ❌ Error: {data.get('error', {}).get('message', '')[:100]}")
        except Exception as e:
            print(f"   ⚠️ colab_download_file: {str(e)[:100]}")

asyncio.run(test_collab_file_tools())