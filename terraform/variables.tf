variable "region" {
  type    = string
  default = "eu-central-1"
}

variable "name" {
  type    = string
  default = "wortschatz"
}

variable "push_image_tag" {
  description = "Tag of the push image in ECR (deploy.sh sets it)"
  type        = string
  default     = "latest"
}

variable "push_schedule" {
  description = "How often pending words are pushed to Anki"
  type        = string
  default     = "rate(3 days)"
}

variable "push_reserved_concurrency" {
  description = "-1 leaves the function unreserved. Set to 1 or higher only if the account's concurrent execution quota permits it"
  type        = number
  default     = -1
}

variable "anki_deck" {
  type    = string
  default = "Wortschatz"
}

variable "english_variant" {
  description = "DeepL target variant for English: EN-GB or EN-US"
  type        = string
  default     = "EN-GB"
}
