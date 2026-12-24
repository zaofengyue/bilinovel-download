package com.bilinovel.downloader.network

class RateLimitExhaustedException(message: String) : RuntimeException(message)
class HumanCheckExhaustedException(message: String) : RuntimeException(message)
class CopyrightRemovedException(message: String) : RuntimeException(message)
class LoginRequiredException(message: String) : RuntimeException(message)
class PermanentImageNotFoundException(message: String) : RuntimeException(message)
class TruncatedContentException(message: String) : RuntimeException(message)
