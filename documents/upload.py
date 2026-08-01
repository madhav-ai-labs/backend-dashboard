from Backend.documents.service import save_upload

async def process_document_upload(file, *args, **kwargs):
    return await save_upload(file, kwargs.get('matter_uid'))
