export interface IncomingDocument {
  id: string
  original_filename: string
  title: string | null
  received: string
  status: string
  file_size: number
  can_download: boolean
  can_preview: boolean
}
