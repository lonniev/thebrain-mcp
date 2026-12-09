- A small class or alternation at a word start becomes search words, so
  `.*[Ww]alsh.*` searches "Walsh" and `.*(Walsh|Perrett).*` searches both. At
  most 8 searches per pattern (`MAX_SEARCH_TERMS`); a pattern needing more is
  treated as having no searchable word.
