package com.kazumaproject.markdownhelperkeyboard.database

import androidx.sqlite.db.SupportSQLiteDatabase

// The legacy fixtures start with a fresh Room database and undo changes back to their target.
internal fun SupportSQLiteDatabase.undoSchemaChangesAfter52() {
    execSQL("DROP TABLE custom_keyboard_input_modes")
    execSQL("ALTER TABLE keyboard_layouts DROP COLUMN romajiMapId")
    execSQL("DROP TABLE learn_event_seq_meta")
    execSQL("ALTER TABLE learn_table DROP COLUMN lastUsedEventSeq")
    execSQL("DROP TABLE learn_bigram_table")
    for (column in listOf("baseScore", "explicitCount", "penaltyCount", "isManualScore")) {
        execSQL("ALTER TABLE learn_table DROP COLUMN $column")
    }
}

internal val migrationsAfter52 = arrayOf(
    AppDatabase.MIGRATION_52_53, AppDatabase.MIGRATION_53_54,
    AppDatabase.MIGRATION_54_55, AppDatabase.MIGRATION_55_56,
    AppDatabase.MIGRATION_56_57, AppDatabase.MIGRATION_57_58,
)
