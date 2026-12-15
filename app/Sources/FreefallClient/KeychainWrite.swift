import Security

public enum KeychainWrite {
    /// Preserve existing credentials on access errors and failed replacements.
    public static func save(update: () -> OSStatus, insert: () -> OSStatus) -> Bool {
        let status = update()
        if status == errSecItemNotFound { return insert() == errSecSuccess }
        return status == errSecSuccess
    }
}
