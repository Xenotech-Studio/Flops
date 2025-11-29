from qcloud_cos import CosConfig, CosS3Client
import logging
import sys

def file_to_url(file, folder_name="", cos_filename=None, download_filename=None):
    """
    参数：
      file: UploadFile 对象，包含文件名及文件流
      folder_name: 上传的目标子文件夹，可选
      cos_filename: COS中存储的文件名（可选，如果提供则使用此名称，否则使用原始文件名）
      download_filename: 下载时展示的文件名（可选，传入原始文件名可保持名称不变）
    返回值：
      上传后的图片 URL
    """
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    secret_id = '***REDACTED***'
    secret_key = '***REDACTED***'
    region = 'ap-guangzhou'
    scheme = 'https'
    config = CosConfig(Region=region, SecretId=secret_id, SecretKey=secret_key, Scheme=scheme)
    client = CosS3Client(config)

    # 处理文件夹名称，确保以 "/" 结尾（如果传入非空）
    folder = folder_name + "/" if (folder_name and not folder_name.endswith("/")) else folder_name
    
    # 如果提供了cos_filename，使用它；否则使用原始文件名
    if cos_filename:
        file_name = cos_filename
    else:
        # 使用 UploadFile 的 filename 属性
        file_name = file.filename
        file_name = file_name.split('/')[-1]  # 仅保留文件名部分
    
    # key = 'IMAGES/' + folder + file_name
    key = folder + file_name

    # 构造图片 URL（使用 sdk 的 uri 方法）
    image_url = config.uri(bucket='flowdrive-1302933783', path=key)

    # Content-Disposition 让浏览器下载时显示原始文件名
    content_disposition = None
    if download_filename:
        # 防止包含路径，只保留名称
        dl_name = download_filename.split('/')[-1]
        content_disposition = f'attachment; filename="{dl_name}"'

    # 使用文件的 file 属性直接获取文件流上传
    response = client.put_object(
        Bucket='flowdrive-1302933783',
        Body=file.file,
        Key=key,
        StorageClass='STANDARD',
        EnableMD5=False,
        ContentDisposition=content_disposition
    )
    logging.info("Image uploaded to COS: %s", image_url)
    return image_url
